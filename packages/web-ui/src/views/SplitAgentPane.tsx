import type { ComponentType } from 'preact';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import { createWorktree, deleteWorktree, readWorktrees, type CreatedTree, type Worktree } from '../commanderOpsApi';
import type { HandoffSource } from '../handoffApi';
import { t } from '../i18n';
import { Square, X } from '../icons';
import { ArrowLeftRight } from '../IconsExtra';
import { ArrowUp, FolderKanban, RefreshCw } from '../openIcons';
import { Artifacts, useArtifactPreview } from '../ReplyArtifacts';
import { readAgent, readThreads, readWorkspaces, startTurn, turnConflict } from '../routeApi';
import { matchesPaneEvent, migrateDiffSessions, resolveRedirectThread, type PaneIdentity, type RaceMeta, type SplitPaneState } from '../splitHelpers';
import {
  beginWrite, controlSelectedTurn, eventVersion, getCommanderBusy,
  getListRevision, getState, getThreadState, observeThreadList, observedRunning,
  refreshThread, saveReceipt, setCommanderBusy, threadKey, useStore, type KnownNode,
} from '../state';
import { agentDisplay, spriteFamily, type AgentHealth, type AgentTarget, type Approval, type ApprovalDecision, type Message, type Thread, type Workspace } from '../types';
import { Modal, Notice } from '../ui';
import type { DiffSession } from './GitDiffModal';
import { checkpointSeq, finalProjection, MessageBlocks, splitHistory, turnMessages, type DiffRequest } from './MessageBlocks';
import { isolationHint, useRepository } from './WorktreeBadge';

const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
const targetExistsInMesh = (target: AgentTarget) =>
  Boolean(getState().nodes.find(row => row.id === target.node)?.adapters.some(entry => entry.id === target.adapter));

export interface PaneRetryState {
  context: string;
  id: string;
  seq?: number;
  workspaceId?: string;
  model?: string;
  effort?: string;
}

export interface PaneLocalState {
  draft: string;
  retry?: PaneRetryState;
  created?: CreatedTree & { thread?: string; targetKey?: string };
  treeTask?: { id: string; source: string; targetKey?: string };
}

export type ReviewStore = { sessions: Map<string, DiffSession> };

export interface SplitDiffRequest {
  paneId: string;
  epoch: number;
  target: AgentTarget;
  workspaceId: string;
  workspaceName?: string;
  root?: string;
  primaryId?: string;
  thread: string;
  tree?: Worktree;
  request?: DiffRequest;
}

export interface PaneStatus extends PaneIdentity {
  workspaceId: string;
  offline: boolean;
  primaryId?: string;
  tree?: Worktree;
  openingPrimary?: boolean;
  reviewReady?: boolean;
  sendReady?: boolean;
  openReady?: boolean;
}

export interface SplitDiffActions {
  fill: (text: string) => boolean;
  send: (text: string, delivered: () => void, report: (message: string) => void) => void;
  openPrimary: (workspace: string, prompt: string, current: () => boolean) => Promise<boolean>;
}

export function RaceBar({
  target, workspaceId, raceMeta, disabled, epoch, onDiff, onNotice, onError, onCleaned,
}: {
  target: AgentTarget;
  workspaceId: string;
  raceMeta: RaceMeta;
  disabled: boolean;
  epoch: number;
  onDiff: () => void;
  onNotice: (message: string) => void;
  onError: (message: string) => void;
  onCleaned: (message: string) => void;
}) {
  const [busy, setBusy] = useState<'merge' | 'clean' | ''>('');
  const [mergeTargetBranch, setMergeTargetBranch] = useState('');
  const [mergeDirtyPaths, setMergeDirtyPaths] = useState<string[]>();
  const [cleanOpen, setCleanOpen] = useState(false);
  const [dirtyPaths, setDirtyPaths] = useState<string[]>();
  const [modalError, setModalError] = useState('');
  const busyRef = useRef(false);
  const mountedRef = useRef(true);
  const epochRef = useRef(epoch);
  epochRef.current = epoch;
  const raceKey = JSON.stringify([target.node, target.adapter, raceMeta.taskId, workspaceId, raceMeta.branch]);
  const raceKeyRef = useRef(raceKey);
  raceKeyRef.current = raceKey;
  const locked = disabled || Boolean(busy);
  const lockHint = busy ? t('cmdBusy') : disabled ? t('cmdDiffLocked') : undefined;

  function closeMerge() {
    setMergeTargetBranch('');
    setMergeDirtyPaths(undefined);
    setModalError('');
  }

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  useEffect(() => {
    busyRef.current = false;
    setBusy('');
    closeMerge();
    setCleanOpen(false);
    setDirtyPaths(undefined);
  }, [raceKey, epoch]);

  async function requestMerge() {
    if (locked || busyRef.current) return;
    const reqEpoch = epoch;
    const reqRaceKey = raceKey;
    const reqTarget = target;
    const reqWorkspaceId = workspaceId;
    const reqBranch = raceMeta.branch;
    const active = () => mountedRef.current && epochRef.current === reqEpoch
      && getState().epoch === reqEpoch && raceKeyRef.current === reqRaceKey;
    busyRef.current = true;
    setBusy('merge');
    setModalError('');
    setMergeDirtyPaths(undefined);
    try {
      // Resolve the repository's true primary checkout (rows[0]), matching merge_target on the backend.
      const entries = await readWorktrees(reqTarget, reqWorkspaceId, AbortSignal.timeout(10_000));
      if (!active()) return;
      const primaryBranch = entries?.[0]?.branch;
      if (typeof primaryBranch !== 'string' || !primaryBranch || primaryBranch === reqBranch) {
        onError(t('diffNoPrimary'));
        return;
      }
      setMergeTargetBranch(primaryBranch);
    } catch (err) {
      if (active()) onError(errorText(err));
    } finally {
      if (raceKeyRef.current === reqRaceKey && epochRef.current === reqEpoch) {
        busyRef.current = false;
        if (mountedRef.current) setBusy('');
      }
    }
  }

  async function confirmMerge() {
    if (!mergeTargetBranch || locked || busyRef.current) return;
    const reqEpoch = epoch;
    const reqRaceKey = raceKey;
    const reqTarget = target;
    const reqWorkspaceId = workspaceId;
    const reqBranch = raceMeta.branch;
    const reqTargetBranch = mergeTargetBranch;
    const active = () => mountedRef.current && epochRef.current === reqEpoch
      && getState().epoch === reqEpoch && raceKeyRef.current === reqRaceKey;
    if (getState().epoch !== reqEpoch) return;
    busyRef.current = true;
    setBusy('merge');
    setModalError('');
    setMergeDirtyPaths(undefined);
    setCommanderBusy(reqEpoch, reqTarget, 'git');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(reqEpoch);
      const { gitActions } = await import('../gitActionsApi');
      if (!active()) return;
      const result = await gitActions(reqTarget, reqWorkspaceId).merge(reqBranch, reqTargetBranch) as
        { ok?: boolean; merged?: boolean; already_up_to_date?: boolean } | undefined;
      if (!active()) return;
      if (!result?.ok || result.merged === false || result.already_up_to_date === true) {
        setModalError(result?.already_up_to_date ? t('raceNothingToMerge') : t('diffAck'));
        return;
      }
      closeMerge();
      onNotice(t('raceMerged', { branch: reqBranch, target: reqTargetBranch }));
    } catch (err) {
      if (!active()) return;
      if (err instanceof ApiError && err.status === 409 && err.code === 'source_worktree_dirty') {
        setModalError(t('raceMergeSourceDirty'));
        if (Array.isArray(err.data?.dirty_paths) && err.data.dirty_paths.length) {
          setMergeDirtyPaths(err.data.dirty_paths.slice(0, 50));
        }
      } else if (err instanceof ApiError && err.status === 409 && err.code === 'nothing_to_merge') {
        setModalError(t('raceNothingToMerge'));
      } else if (err instanceof ApiError && err.status === 409 && err.code === 'merge_conflict') {
        setModalError(t('diffConflict'));
      } else if (err instanceof ApiError && err.status === 409 && err.code === 'branch_changed') {
        setModalError(t('diffBranchChanged'));
      } else if (err instanceof ApiError && err.status === 403) {
        setModalError(t('desktopGitOnly'));
      } else {
        setModalError(errorText(err));
      }
    } finally {
      end?.();
      setCommanderBusy(reqEpoch, reqTarget);
      if (raceKeyRef.current === reqRaceKey && epochRef.current === reqEpoch) {
        busyRef.current = false;
        if (mountedRef.current) setBusy('');
      }
    }
  }

  async function confirmClean() {
    if (locked || busyRef.current) return;
    const reqEpoch = epoch;
    const reqRaceKey = raceKey;
    const reqTarget = target;
    const reqParentWorkspaceId = raceMeta.parentWorkspaceId;
    const reqTaskId = raceMeta.taskId;
    const reqBranch = raceMeta.branch;
    const active = () => mountedRef.current && epochRef.current === reqEpoch
      && getState().epoch === reqEpoch && raceKeyRef.current === reqRaceKey;
    if (getState().epoch !== reqEpoch) return;
    busyRef.current = true;
    setBusy('clean');
    setModalError('');
    setCommanderBusy(reqEpoch, reqTarget, 'git');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(reqEpoch);
      // Never force-delete from Fan-out cleanup (force = false -> force=0).
      const result = await deleteWorktree(reqTarget, reqParentWorkspaceId, reqTaskId, false, false);
      if (!result?.ok) throw new Error(t('worktreeAck'));
      if (!active()) return;
      setCleanOpen(false);
      setDirtyPaths(undefined);
      onCleaned(t('raceCleaned', { branch: reqBranch }));
    } catch (err) {
      if (!active()) return;
      if (err instanceof ApiError && err.status === 409 && err.code === 'dirty_worktree') {
        setDirtyPaths((err.data?.dirty_paths ?? []).slice(0, 50));
      } else if (err instanceof ApiError && err.status === 403) {
        setModalError(t('desktopGitOnly'));
      } else {
        setModalError(errorText(err));
      }
    } finally {
      end?.();
      setCommanderBusy(reqEpoch, reqTarget);
      if (raceKeyRef.current === reqRaceKey && epochRef.current === reqEpoch) {
        busyRef.current = false;
        if (mountedRef.current) setBusy('');
      }
    }
  }

  return <>
    <div class="cmd-race-bar">
      <code title={raceMeta.branch}>{raceMeta.branch}</code>
      <div class="row cmd-race-actions">
        <button type="button" class="war-mini-btn" disabled={Boolean(busy)} title={busy ? lockHint : undefined} onClick={onDiff}>{t('raceDiff')}</button>
        <button type="button" class="war-mini-btn" disabled={locked} title={lockHint} onClick={() => void requestMerge()}>{t('raceMerge')}</button>
        <button type="button" class="war-mini-btn" disabled={locked} title={lockHint} onClick={() => {
          setModalError('');
          setDirtyPaths(undefined);
          setCleanOpen(true);
        }}>{t('raceClean')}</button>
      </div>
    </div>
    {mergeTargetBranch && <Modal title={t('raceMerge')} busy={busy === 'merge'} close={closeMerge}>
      <div class="stack">
        <p>{t('diffMergeConfirm', { branch: raceMeta.branch, target: mergeTargetBranch })}</p>
        {modalError && <Notice error>{modalError}</Notice>}
        {mergeDirtyPaths && mergeDirtyPaths.length > 0 && <pre tabIndex={0}>{mergeDirtyPaths.join('\n')}</pre>}
        <div class="row wrap spread">
          <button type="button" disabled={busy === 'merge'} title={busy ? lockHint : undefined} onClick={closeMerge}>{t('cancel')}</button>
          <button type="button" class="danger" disabled={locked} title={lockHint} onClick={() => void confirmMerge()}>{t('raceMerge')}</button>
        </div>
      </div>
    </Modal>}
    {cleanOpen && <Modal title={t('raceClean')} busy={busy === 'clean'} close={() => setCleanOpen(false)}>
      <div class="stack cmd-tree-confirm">
        {dirtyPaths ? <>
          <p>{t('raceDirtyBlocked')}</p>
          {dirtyPaths.length > 0 && <pre tabIndex={0}>{dirtyPaths.join('\n')}</pre>}
        </> : <p>{t('raceCleanConfirm', { branch: raceMeta.branch })}</p>}
        {modalError && <Notice error>{modalError}</Notice>}
        <div class="row wrap spread">
          <button type="button" disabled={busy === 'clean'} title={busy ? lockHint : undefined} onClick={() => setCleanOpen(false)}>
            {dirtyPaths ? t('close') : t('cancel')}
          </button>
          {!dirtyPaths && <button type="button" class="danger" disabled={locked} title={lockHint} onClick={() => void confirmClean()}>
            {t('raceClean')}
          </button>}
        </div>
      </div>
    </Modal>}
  </>;
}

type ApprovalViewProps = {
  approval: Approval;
  busy: boolean;
  busyHint?: string;
  confirm?: boolean;
  answer: (decision: ApprovalDecision) => void;
};

export default function SplitAgentPane({
  pane, epoch, focused, canClose, nodes, demo, isolated, initialLocal, ApprovalView, submitApproval,
  onFocus, onChange, onClose, onOpenDiff, onNotice, onOpenHandoff, onSetIsolated,
  onSendingChange, onLocalChange, onStatusChange, onClearRetry, diffActions, activeDiff, reviews,
}: {
  pane: SplitPaneState;
  epoch: number;
  focused: boolean;
  canClose: boolean;
  nodes: KnownNode[];
  demo: boolean;
  isolated: boolean;
  initialLocal?: PaneLocalState;
  ApprovalView: ComponentType<ApprovalViewProps>;
  submitApproval: (target: AgentTarget, thread: string, epoch: number, approval: Approval, decision: ApprovalDecision) => Promise<void>;
  onFocus: () => void;
  onChange: (patch: Partial<SplitPaneState>, expected?: PaneIdentity) => void;
  onClose: () => void;
  onOpenDiff: (req: SplitDiffRequest) => void;
  onNotice: (message: string) => void;
  onOpenHandoff: (source: HandoffSource) => void;
  onSetIsolated: (enabled: boolean) => void;
  onSendingChange?: (sending: boolean) => void;
  onLocalChange?: (local: PaneLocalState) => void;
  onStatusChange?: (status: PaneStatus) => void;
  diffActions?: Map<string, SplitDiffActions>;
  activeDiff?: SplitDiffRequest;
  reviews?: ReviewStore;
  onClearRetry?: (expected: PaneIdentity) => void;
}) {
  // Never fall back to nodes[0] or adapters[0] when a pane's target disappears.
  const node = nodes.find(row => row.id === pane.nodeId);
  const nodeId = pane.nodeId;
  const agent = node?.adapters.find(entry => entry.id === pane.adapterId);
  const adapterId = pane.adapterId;
  const targetMissing = !node || !agent;
  const target = useMemo<AgentTarget>(() => ({ node: nodeId, adapter: adapterId }), [nodeId, adapterId]);
  const targetKey = !targetMissing && nodeId && adapterId ? JSON.stringify([nodeId, adapterId]) : '';
  const identity = useMemo(() => ({ nodeId, adapterId, threadId: pane.threadId }), [nodeId, adapterId, pane.threadId]);
  const key = !targetMissing ? threadKey(target, pane.threadId) : '';
  const scopeKey = JSON.stringify([pane.nodeId, pane.adapterId, pane.threadId, pane.threadId ? '' : pane.workspaceId]);

  // Strictly scope live state & running flags to this pane's verified (nodeId, adapterId, threadId) triple.
  const live = useStore(state => {
    if (targetMissing || !matchesPaneEvent(identity, { node_id: target.node, adapter_id: target.adapter, thread_id: pane.threadId })) {
      return getThreadState(state, '');
    }
    return getThreadState(state, key);
  });
  const knownRunning = useStore(state => (!targetMissing && pane.threadId ? observedRunning(state, key) : false));
  const recovery = useStore(state => state.recovery);
  const listRevision = useStore(state => (targetMissing ? 0 : getListRevision(state, target)));
  const busy = useStore(state => (targetMissing ? undefined : getCommanderBusy(state, target)));

  const [threadState, setThreadState] = useState<{ scope: string; rows: Thread[]; ready: boolean }>(
    () => ({ scope: '', rows: [], ready: false }),
  );
  const [workspaceState, setWorkspaceState] = useState<{ scope: string; rows: Workspace[]; ready: boolean }>(
    () => ({ scope: '', rows: [], ready: false }),
  );
  const [healthState, setHealthState] = useState<{ scope: string; value?: AgentHealth }>(
    () => ({ scope: '' }),
  );
  const [loading, setLoading] = useState(false);
  const [listError, setListError] = useState('');
  const [workspaceError, setWorkspaceError] = useState('');
  const [detailError, setDetailError] = useState('');
  const [actionError, setActionError] = useState('');
  const [paneNotice, setPaneNotice] = useState('');
  const [refreshTick, setRefreshTick] = useState(0);
  const [wsRefresh, setWsRefresh] = useState(0);
  const [draft, setDraft] = useState(() => initialLocal?.draft ?? '');
  const draftSeqRef = useRef(0);
  const openPrimarySeqRef = useRef(0);
  const statusRef = useRef<PaneStatus>();
  const [rawCreated, setCreated] = useState<(CreatedTree & { thread?: string; targetKey?: string }) | undefined>(() => initialLocal?.created);
  const created = targetKey && rawCreated?.targetKey === targetKey ? rawCreated : undefined;
  const [sending, setSending] = useState(false);
  const retryId = useRef<PaneRetryState | undefined>(initialLocal?.retry);
  const treeTask = useRef<{ id: string; source: string; targetKey?: string } | undefined>(initialLocal?.treeTask);
  const scopedTreeTask = targetKey && treeTask.current?.targetKey === targetKey ? treeTask.current : undefined;
  const localRef = useRef<PaneLocalState>({
    draft: initialLocal?.draft ?? '',
    retry: initialLocal?.retry,
    created: initialLocal?.created,
    treeTask: initialLocal?.treeTask,
  });
  const sendingRef = useRef(false);
  const mountedRef = useRef(true);
  const versionRef = useRef(0);
  const tripleRef = useRef('');
  const triple = JSON.stringify([pane.paneId, pane.nodeId, pane.adapterId, pane.threadId, epoch]);
  if (tripleRef.current !== triple) {
    tripleRef.current = triple;
    versionRef.current++;
  }
  const feed = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const pendingReview = useRef<{ targetKey: string; thread: string; workspace: string; prompt: string }>();
  const pendingRedirect = useRef<{ nodeId: string; adapterId: string; from: string; to: string }>();
  const pinned = useRef(true);
  const artifact = useArtifactPreview(nodeId);

  const onSendingChangeRef = useRef(onSendingChange);
  onSendingChangeRef.current = onSendingChange;
  const onLocalChangeRef = useRef(onLocalChange);
  onLocalChangeRef.current = onLocalChange;
  const onStatusChangeRef = useRef(onStatusChange);
  onStatusChangeRef.current = onStatusChange;
  const onClearRetryRef = useRef(onClearRetry);
  onClearRetryRef.current = onClearRetry;
  const onNoticeRef = useRef(onNotice);
  onNoticeRef.current = onNotice;

  const syncLocal = useCallback((patch: Partial<PaneLocalState>) => {
    localRef.current = { ...localRef.current, ...patch };
    onLocalChangeRef.current?.(localRef.current);
  }, []);
  const updateDraft = useCallback((value: string) => {
    draftSeqRef.current++;
    setDraft(value);
    syncLocal({ draft: value });
  }, [syncLocal]);
  const updateRetry = useCallback((value: PaneRetryState | undefined) => {
    retryId.current = value;
    syncLocal({ retry: value });
  }, [syncLocal]);
  const updateCreated = useCallback((value: (CreatedTree & { thread?: string; targetKey?: string }) | undefined) => {
    setCreated(value);
    syncLocal({ created: value });
  }, [syncLocal]);
  const updateTreeTask = useCallback((value: { id: string; source: string; targetKey?: string } | undefined) => {
    treeTask.current = value;
    syncLocal({ treeTask: value });
  }, [syncLocal]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      onSendingChangeRef.current?.(false);
    };
  }, [pane.paneId]);

  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;

  useEffect(() => {
    setWorkspaceError('');
    if (!targetKey) {
      setWorkspaceState(prev => (prev.scope ? { scope: '', rows: [], ready: false } : prev));
      setHealthState(prev => (prev.scope ? { scope: '' } : prev));
      return;
    }
    setWorkspaceState(prev => (prev.scope === targetKey ? prev : { scope: targetKey, rows: [], ready: false }));
    setHealthState(prev => (prev.scope === targetKey ? prev : { scope: targetKey }));
    const abort = new AbortController();
    void readWorkspaces(target, abort.signal)
      .then(rows => {
        if (!abort.signal.aborted && getState().epoch === epoch) {
          setWorkspaceState({ scope: targetKey, rows, ready: true });
          setWorkspaceError('');
        }
      })
      .catch(err => {
        if (!abort.signal.aborted && getState().epoch === epoch) {
          setWorkspaceState({ scope: targetKey, rows: [], ready: false });
          setWorkspaceError(errorText(err));
        }
      });
    void readAgent(target, abort.signal)
      .then(value => {
        if (!abort.signal.aborted && getState().epoch === epoch) setHealthState({ scope: targetKey, value });
      })
      .catch(() => {
        if (!abort.signal.aborted && getState().epoch === epoch) setHealthState({ scope: targetKey });
      });
    return () => abort.abort();
  }, [targetKey, target, recovery, refreshTick, wsRefresh, epoch]);

  useEffect(() => {
    setListError('');
    if (!targetKey) {
      setThreadState(prev => (prev.scope ? { scope: '', rows: [], ready: false } : prev));
      return;
    }
    setThreadState(prev => (prev.scope === targetKey ? prev : { scope: targetKey, rows: [], ready: false }));
    const abort = new AbortController();
    const readAt = eventVersion();
    void readThreads(target, abort.signal)
      .then(result => {
        if (abort.signal.aborted || getState().epoch !== epoch) return;
        setThreadState({ scope: targetKey, rows: result.threads, ready: true });
        observeThreadList(target, result.threads, readAt, epoch);
      })
      .catch(err => {
        if (abort.signal.aborted || getState().epoch !== epoch) return;
        setThreadState({ scope: targetKey, rows: [], ready: false });
        setListError(errorText(err));
      });
    return () => abort.abort();
  }, [targetKey, target, listRevision, recovery, refreshTick, epoch]);

  useEffect(() => {
    if (targetMissing || !pane.threadId || !nodeId || !adapterId) {
      setLoading(false);
      setDetailError('');
      return;
    }
    const abort = new AbortController();
    setLoading(true);
    setDetailError('');
    void refreshThread(target, pane.threadId, epoch, abort.signal)
      .then(() => { if (!abort.signal.aborted && getState().epoch === epoch) setDetailError(''); })
      .catch(err => { if (!abort.signal.aborted && getState().epoch === epoch) setDetailError(errorText(err)); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [key, live.revision, recovery, refreshTick, epoch, pane.threadId, target, nodeId, adapterId, targetMissing]);

  const threadsReady = Boolean(targetKey) && threadState.scope === targetKey && threadState.ready;
  const threads = threadsReady ? threadState.rows : [];
  const workspacesReady = Boolean(targetKey) && workspaceState.scope === targetKey && workspaceState.ready;
  const workspaces = workspacesReady ? workspaceState.rows : [];
  const health = targetKey && healthState.scope === targetKey ? healthState.value : undefined;

  const links = useMemo(() => new Map(), [key]);
  const seq = checkpointSeq(live);
  const confirmed = finalProjection(live) ? seq : undefined;
  const { earlier, tail } = useMemo(
    () => (targetMissing ? { earlier: [] as Message[], tail: [] as Message[] } : splitHistory(live.detail?.messages, links, confirmed, live.prompt)),
    [targetMissing, live.detail?.messages, links, confirmed, live.prompt],
  );
  const rows = useMemo(() => (targetMissing ? [] : turnMessages(tail, live)), [targetMissing, tail, live]);
  const artifacts = useMemo(
    () => (targetMissing ? [] : [...new Map([...(live.detail?.artifacts ?? []), ...live.artifacts].map(row => [row.url, row])).values()]),
    [targetMissing, live.detail?.artifacts, live.artifacts],
  );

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

  const label = agentDisplay(adapterId, agent?.display_name);
  const accent = spriteFamily(adapterId)[1];
  const running = !targetMissing && Boolean(pane.threadId && knownRunning);
  const capabilities = { ...(targetMissing ? undefined : agent?.capabilities), ...health?.capabilities };
  const steer = running && capabilities.steer === true;
  const restart = steer && (health?.steer_mode ?? agent?.steer_mode) === 'restart';
  const restartHintId = `steer-restart-hint-${pane.paneId}`;
  const unavailable = targetMissing || node.online === false || (agent.online ?? health?.online) === false;
  const blocked = sending || Boolean(busy) || unavailable;
  const offlineHint = targetMissing ? t('splitTargetUnavailable') : t('agentOffline', { node: node?.name ?? nodeId, label });
  const blockHint = unavailable ? offlineHint : blocked ? t('cmdBusy') : undefined;
  const placeholder = targetMissing ? t('splitTargetUnavailable') : running ? (steer ? t('steerHint') : t('noSteer')) : t('sendHint', { node: node?.name ?? nodeId, label });
  const inputHint = blockHint || (running && !steer ? t('noSteer') : undefined);
  const canControl = running && !blocked && Boolean(live.detail);
  const listedThread = threads.find(row => row.id === pane.threadId);
  const draftTree = !targetMissing && !pane.threadId && !created?.thread ? created : undefined;
  const sessionTree = !targetMissing && pane.threadId && created?.thread === pane.threadId ? created : undefined;
  const hasExplicitWorkspace = !pane.threadId && Boolean(pane.workspaceId);
  const pickedWorkspace = workspacesReady && hasExplicitWorkspace && workspaces.some(w => w.id === pane.workspaceId)
    ? pane.workspaceId : '';
  const workspaceMissing = !targetMissing && workspacesReady && hasExplicitWorkspace && !pickedWorkspace
    && (!draftTree || !workspaces.some(w => w.id === draftTree.workspace_id));
  const source = !workspacesReady ? ''
    : hasExplicitWorkspace
      ? pickedWorkspace
      : (scopedTreeTask
        ? (workspaces.some(w => w.id === scopedTreeTask.source) ? scopedTreeTask.source : '')
        : (workspaces.length === 1 ? workspaces[0].id : ''));
  const activeWorkspaceId = targetMissing ? ''
    : pane.threadId
      ? (live.detail?.workspace_id || listedThread?.workspace_id || sessionTree?.workspace_id || pane.workspaceId || '')
      : draftTree?.workspace_id ?? source;
  const activeWorkspace = draftTree?.workspace ?? workspaces.find(w => w.id === activeWorkspaceId);
  const [repo, retryRepo] = useRepository(target, !demo && !targetMissing && activeWorkspaceId ? activeWorkspaceId : '', recovery, activeWorkspace?.path);
  const showIsolation = !demo && !targetMissing && !pane.threadId && workspacesReady && (!!draftTree || !repo || repo.git || !!repo.error);
  const isolate = showIsolation && isolated && !draftTree;
  const hint = isolate && !workspaceMissing ? isolationHint(source, repo) : '';
  const primaryId = repo?.primaryPath && workspaces.find(w => (w.path || w.id) === repo.primaryPath)?.id;
  const raceTree = useMemo(() => pane.raceMeta && { task_id: pane.raceMeta.taskId, branch: pane.raceMeta.branch }, [pane.raceMeta]);
  const tree = raceTree ?? draftTree ?? (sessionTree?.workspace_id === activeWorkspaceId ? sessionTree : repo?.tree);
  const ready = !blocked && !hint && !workspaceMissing && (running
    ? steer && canControl
    : (pane.threadId ? Boolean(live.detail) : workspacesReady));
  const canSend = ready && !statusRef.current?.openingPrimary && Boolean(draft.trim());
  const sendHint = inputHint || hint || (workspaceMissing ? t('splitWorkspaceUnavailable') : !ready ? t('readFirst')
    : statusRef.current?.openingPrimary ? t('cmdBusy') : t('cmdPromptRequired'));
  const reviewReady = ready && !demo && !isolate && !restart && !live.redirect && !!activeWorkspaceId;
  const sendReady = reviewReady && Boolean(pane.threadId || !draft);
  const openReady = reviewReady && threadsReady && !draft;
  const gitDisabled = blocked || running || demo || (pane.threadId !== '' && !live.detail);

  const publishStatus = useCallback((status: PaneStatus) => {
    statusRef.current = status;
    onStatusChangeRef.current?.(status);
  }, []);
  // A new diff, even on the same thread, owns a separate switch and lock.
  useLayoutEffect(() => () => {
    openPrimarySeqRef.current++;
    statusRef.current = undefined;
  }, [activeDiff, triple, activeWorkspaceId, recovery]);
  useLayoutEffect(() => {
    publishStatus({ ...identity, workspaceId: activeWorkspaceId, offline: unavailable, primaryId, tree,
      reviewReady, sendReady, openReady, openingPrimary: !!statusRef.current?.openingPrimary });
  }, [activeDiff, triple, identity, activeWorkspaceId, recovery, unavailable, primaryId, tree, reviewReady, sendReady, openReady, publishStatus]);

  const openDiff = useCallback((request: DiffRequest = {}) => {
    if (targetMissing || !activeWorkspaceId) return;
    onOpenDiff({
      paneId: pane.paneId,
      epoch,
      target,
      workspaceId: activeWorkspaceId,
      workspaceName: activeWorkspace?.name,
      root: activeWorkspace?.path,
      primaryId,
      thread: pane.threadId,
      tree,
      request,
    });
  }, [targetMissing, activeWorkspaceId, pane.paneId, epoch, target, activeWorkspace?.name, activeWorkspace?.path, primaryId, pane.threadId, tree, onOpenDiff]);

  const prevScopeRef = useRef({ key: scopeKey, thread: pane.threadId });
  useEffect(() => {
    const previous = prevScopeRef.current;
    if (previous.key === scopeKey) return;
    prevScopeRef.current = { key: scopeKey, thread: pane.threadId };
    pinned.current = true;
    const redirect = pendingRedirect.current;
    pendingRedirect.current = undefined;
    const followed = !!targetKey && redirect?.nodeId === nodeId && redirect.adapterId === adapterId &&
      redirect.from === previous.thread && redirect.to === pane.threadId;
    const localTree = localRef.current.created;
    const keepTree = targetKey && pane.threadId && localTree?.targetKey === targetKey &&
      (localTree.thread === pane.threadId || (followed && localTree.thread === previous.thread))
      ? { ...localTree, thread: pane.threadId } : undefined;
    const pending = pendingReview.current;
    pendingReview.current = undefined;
    const review = pending?.targetKey === targetKey && pending.thread === pane.threadId &&
      pending.workspace === pane.workspaceId && live.detail?.workspace_id === pending.workspace
      ? pending : undefined;
    updateRetry(undefined);
    if (!followed) updateDraft(review?.prompt ?? '');
    if (review && !review.prompt) openDiff();
    updateCreated(keepTree);
    updateTreeTask(undefined);
    artifact.close();
    setActionError('');
    setPaneNotice('');
    setDetailError('');
  }, [scopeKey, nodeId, adapterId, pane.threadId, pane.workspaceId, targetKey, live.detail, openDiff, artifact.close, updateRetry, updateDraft, updateCreated, updateTreeTask]);

  // A receipt may identify the canonical thread before (or instead of) thread.updated.
  const stageRedirect = useCallback((from: string, to: string) => {
    pendingRedirect.current = { nodeId: target.node, adapterId: target.adapter, from, to };
    if (reviews) reviews.sessions = migrateDiffSessions(reviews.sessions, target, from, to);
  }, [target, reviews]);

  // Consume the previous hop before following another redirect in the same logical conversation.
  useEffect(() => {
    if (targetKey && pane.threadId && live.redirect && live.redirect !== pane.threadId) {
      stageRedirect(pane.threadId, live.redirect);
      onChangeRef.current({ threadId: live.redirect }, identity);
    }
  }, [targetKey, pane.threadId, live.redirect, identity, stageRedirect]);

  // Keep callbacks current without putting drafts or closures in the parent render state.
  useLayoutEffect(() => {
    if (!diffActions || !reviewReady) return;
    diffActions.set(pane.paneId, {
      fill(text) {
        if (statusRef.current?.openingPrimary || sendingRef.current) return false;
        const previous = localRef.current.draft;
        updateDraft(previous ? previous + '\n\n' + text : text);
        onFocus();
        requestAnimationFrame(() => { if (tripleRef.current === triple) composer.current?.focus(); });
        return true;
      },
      send,
      async openPrimary(workspace, prompt, stillCurrent) {
        const status = statusRef.current;
        if (!status?.openReady || status.openingPrimary || sendingRef.current ||
          localRef.current.draft || !stillCurrent()) return false;
        const dest = threads.find(row => row.workspace_id === workspace && row.id !== pane.threadId);
        if (!dest) return false;
        const reqSeq = ++openPrimarySeqRef.current;
        const startDraftSeq = draftSeqRef.current;
        const startRecovery = getState().recovery;
        const version = versionRef.current;
        publishStatus({ ...status, openingPrimary: true });
        try {
          const signal = AbortSignal.timeout(10_000);
          const read = (id: string) => getThreadState(getState(), threadKey(target, id));
          const detailAlias = (id: string, reported: unknown) =>
            typeof reported === 'string' && reported && reported !== id ? reported : undefined;
          let resolvedId = dest.id;
          // Verify the listed thread, then at most one canonical destination under the same lock.
          for (;;) {
            const before = read(resolvedId).detailVersion ?? 0;
            const detail = await refreshThread(target, resolvedId, epoch, signal);
            const state = getState();
            if (!mountedRef.current || versionRef.current !== version || state.epoch !== epoch || state.recovery !== startRecovery ||
              openPrimarySeqRef.current !== reqSeq || draftSeqRef.current !== startDraftSeq || !stillCurrent()) return false;
            const refreshed = read(resolvedId);
            const listed = read(dest.id);
            if (!detail || refreshed.detail !== detail || (refreshed.detailVersion ?? 0) <= before ||
              detail.workspace_id !== workspace || listed.detail?.workspace_id !== workspace || read(pane.threadId).redirect) return false;
            // Recheck both sources after the second read: a conflicting SSE may have arrived meanwhile.
            const alias = detailAlias(dest.id, listed.detail.id);
            if (alias && listed.redirect && alias !== listed.redirect) return false;
            const next = alias ?? resolveRedirectThread(target, dest.id, (_node, _adapter, id) => read(id).redirect);
            if (next === pane.threadId || read(next).redirect) return false;
            if (next === resolvedId) {
              if (detailAlias(resolvedId, detail.id)) return false;
              break;
            }
            if (resolvedId !== dest.id) return false;
            resolvedId = next;
          }
          pendingReview.current = { targetKey, thread: resolvedId, workspace, prompt };
          onFocus();
          onChangeRef.current({ threadId: resolvedId, workspaceId: workspace, raceMeta: undefined }, identity);
          return true;
        } catch {
          return false;
        } finally {
          if (mountedRef.current && openPrimarySeqRef.current === reqSeq && statusRef.current) {
            publishStatus({ ...statusRef.current, openingPrimary: false });
          }
        }
      },
    });
    return () => { diffActions.delete(pane.paneId); };
  });

  async function syncAfterControl(reqTarget: AgentTarget, reqThreadId: string, reqEpoch: number, stillSame: () => boolean): Promise<boolean> {
    if (!reqThreadId) return true;
    if (!stillSame()) return false;
    try {
      await refreshThread(reqTarget, reqThreadId, reqEpoch, AbortSignal.timeout(10_000));
      if (stillSame()) setDetailError('');
      return true;
    } catch (error) {
      if (stillSame()) setDetailError(t('syncError', { error: errorText(error) }));
      return false;
    }
  }

  async function send(text = draft.trim(), delivered?: () => void, report?: (message: string) => void) {
    if (sendingRef.current || statusRef.current?.openingPrimary || !ready || !text.trim() ||
      !nodeId || !adapterId || (delivered && !sendReady)) return;
    const reqTarget: AgentTarget = { node: nodeId, adapter: adapterId };
    if (getCommanderBusy(getState(), reqTarget)) return;
    const reqPaneId = pane.paneId;
    const reqThreadId = pane.threadId;
    const reqKey = key;
    const reqTargetKey = JSON.stringify([reqTarget.node, reqTarget.adapter]);
    const reqEpoch = epoch;
    const reqVersion = versionRef.current;
    const reqRunning = running;
    const reqIsolate = isolate;
    const reqSource = source;
    const reqDraftTree = draftTree;
    const reqActiveWorkspace = reqThreadId ? activeWorkspaceId : source;
    const reqExpected: PaneIdentity = { nodeId: reqTarget.node, adapterId: reqTarget.adapter, threadId: reqThreadId };
    const samePane = () => mountedRef.current && versionRef.current === reqVersion
      && getState().epoch === reqEpoch && targetExistsInMesh(reqTarget);
    pinned.current = true;
    sendingRef.current = true;
    onSendingChangeRef.current?.(true);
    setSending(true);
    setActionError('');
    setPaneNotice('');
    setCommanderBusy(reqEpoch, reqTarget, reqRunning ? 'steer' : 'send');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(reqEpoch);
      if (reqRunning) {
        await controlSelectedTurn(reqTarget, reqThreadId, 'steer', text);
        delivered?.();
        if (samePane()) {
          updateRetry(undefined);
          if (!delivered) updateDraft('');
        } else if (!delivered && !mountedRef.current && getState().epoch === reqEpoch && targetExistsInMesh(reqTarget)) {
          onChangeRef.current({ threadId: reqThreadId }, reqExpected);
        }
        const synced = await syncAfterControl(reqTarget, reqThreadId, reqEpoch, samePane);
        if (!synced && samePane()) setPaneNotice(t('splitSteerSent'));
        return;
      }
      let prepared = reqDraftTree;
      if (reqIsolate) {
        const activeTask = treeTask.current?.targetKey === reqTargetKey ? treeTask.current : undefined;
        const retry = !!activeTask;
        const task = activeTask ?? { targetKey: reqTargetKey, source: reqSource, id: newId() };
        updateTreeTask(task);
        prepared = await createWorktree(reqTarget, reqSource, task.id, retry);
        if (!samePane()) {
          if (!mountedRef.current && getState().epoch === reqEpoch && targetExistsInMesh(reqTarget)) {
            treeTask.current = task;
            syncLocal({ created: { ...prepared, targetKey: reqTargetKey }, treeTask: task });
            onNoticeRef.current?.(t('splitWorktreeCreatedPaused', { branch: prepared.branch }));
          }
          return;
        }
        updateCreated({ ...prepared, targetKey: reqTargetKey });
        setWsRefresh(n => n + 1);
      }
      const workspace = reqThreadId ? reqActiveWorkspace : (prepared?.workspace_id ?? reqSource);
      const body = {
        prompt: text,
        thread_id: reqThreadId || undefined,
        workspace_id: workspace || undefined,
      };
      const context = JSON.stringify(body);
      let entry = retryId.current;
      if (entry?.context !== context) {
        const latest = getThreadState(getState(), reqKey);
        entry = {
          context,
          id: newId(),
          seq: reqThreadId ? (latest.detail?.turn_seq ?? latest.turnSeq) : undefined,
          workspaceId: workspace || undefined,
          model: '',
          effort: '',
        };
        updateRetry(entry);
      }
      const requestId = entry.id;
      const expectedSeq = entry.seq;
      const readAt = eventVersion();
      const receipt = await startTurn(reqTarget, { ...body, request_id: requestId, expected_turn_seq: expectedSeq });
      if (!receipt?.thread_id) throw new Error(t('retryId'));
      if (getState().epoch !== reqEpoch) return;
      // Save under the immutable original target whenever the epoch still matches.
      const id = saveReceipt(reqTarget, receipt, text, requestId, readAt);
      delivered?.();
      const patch: Partial<SplitPaneState> = prepared ? { threadId: id, workspaceId: prepared.workspace_id } : { threadId: id };
      if (!samePane()) {
        // Forward only if unmounted (e.g. promoted to primary) and caller verifies matching identity.
        if ((!delivered || id !== reqThreadId) && !mountedRef.current && reqPaneId && targetExistsInMesh(reqTarget)) {
          onChangeRef.current(patch, reqExpected);
        }
        return;
      }
      if (prepared) updateCreated({ ...prepared, thread: id, targetKey: reqTargetKey });
      updateRetry(undefined);
      if (!delivered) updateDraft('');
      if (id !== reqThreadId) {
        if (reqThreadId || delivered) stageRedirect(reqThreadId, id);
        onChangeRef.current(patch, reqExpected);
      }
    } catch (err) {
      const conflict = turnConflict(err);
      if (samePane()) {
        (report ?? setActionError)(conflict || errorText(err));
        if (conflict) {
          updateRetry(undefined);
          await syncAfterControl(reqTarget, reqThreadId, reqEpoch, samePane);
        }
      } else if (!mountedRef.current && conflict && getState().epoch === reqEpoch) {
        retryId.current = undefined;
        localRef.current = { ...localRef.current, retry: undefined };
        onClearRetryRef.current?.(reqExpected);
        if (reqThreadId && targetExistsInMesh(reqTarget)) {
          void refreshThread(reqTarget, reqThreadId, reqEpoch, AbortSignal.timeout(10_000)).catch(() => {});
        }
      }
    } finally {
      end?.();
      setCommanderBusy(reqEpoch, reqTarget);
      sendingRef.current = false;
      onSendingChangeRef.current?.(false);
      if (mountedRef.current) setSending(false);
    }
  }

  async function stop() {
    if (!canControl || targetMissing) return;
    const reqTarget: AgentTarget = { node: nodeId, adapter: adapterId };
    if (getCommanderBusy(getState(), reqTarget)) return;
    const reqThreadId = pane.threadId;
    const reqEpoch = epoch;
    const reqVersion = versionRef.current;
    const samePane = () => mountedRef.current && versionRef.current === reqVersion
      && getState().epoch === reqEpoch && targetExistsInMesh(reqTarget);
    setActionError('');
    setCommanderBusy(reqEpoch, reqTarget, 'stop');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(reqEpoch);
      await controlSelectedTurn(reqTarget, reqThreadId, 'stop');
      await syncAfterControl(reqTarget, reqThreadId, reqEpoch, samePane);
    } catch (err) {
      const conflict = turnConflict(err);
      if (samePane()) {
        setActionError(conflict || errorText(err));
        if (conflict) await syncAfterControl(reqTarget, reqThreadId, reqEpoch, samePane);
      } else if (!mountedRef.current && conflict && getState().epoch === reqEpoch && reqThreadId && targetExistsInMesh(reqTarget)) {
        void refreshThread(reqTarget, reqThreadId, reqEpoch, AbortSignal.timeout(10_000)).catch(() => {});
      }
    } finally {
      end?.();
      setCommanderBusy(reqEpoch, reqTarget);
    }
  }

  async function handleApproval(approval: Approval, decision: ApprovalDecision) {
    if (blocked || targetMissing || !pane.threadId) return;
    const reqTarget: AgentTarget = { node: nodeId, adapter: adapterId };
    if (getCommanderBusy(getState(), reqTarget)) return;
    const reqThreadId = pane.threadId;
    const reqEpoch = epoch;
    const reqVersion = versionRef.current;
    const samePane = () => mountedRef.current && versionRef.current === reqVersion
      && getState().epoch === reqEpoch && targetExistsInMesh(reqTarget);
    setActionError('');
    setCommanderBusy(reqEpoch, reqTarget, 'approval');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(reqEpoch);
      await submitApproval(reqTarget, reqThreadId, reqEpoch, approval, decision);
    } catch (err) {
      if (samePane()) setActionError(errorText(err));
    } finally {
      end?.();
      setCommanderBusy(reqEpoch, reqTarget);
    }
  }

  const renderMessage = (message: Message, idx: number, streaming = false) =>
    <article key={`${key}:${idx}:${message.id ?? ''}`} data-role={message.role}>
      <div class="msg-body">
        <span class="message-author">{message.role === 'user' ? t('you') : message.role === 'system' ? t('system') : label}</span>
        {message.role === 'assistant' || message.blocks?.length
          ? <MessageBlocks message={message} node={nodeId} preview={artifact.open} streaming={streaming} openDiff={openDiff}/>
          : <div class="prose-line">{message.text}</div>}
      </div>
    </article>;

  const hasCurrentInList = !pane.threadId || threads.some(row => row.id === pane.threadId);
  const currentTitle = live.detail?.title || listedThread?.title || pane.raceMeta?.label || pane.threadId || t('threadInfo');

  return <article class={'cmd-chat cmd-split-pane' + (focused ? ' is-focused' : '')}
    data-pane-id={pane.paneId} data-focused={focused ? 'true' : 'false'}
    style={{ '--unit': accent }} aria-label={`${node?.name ?? nodeId} · ${label}`}
    onMouseDown={onFocus} onFocusCapture={onFocus}>
    <header class="cmd-split-head">
      <div class="cmd-split-pickers">
        <select aria-label={t('machine')} value={node ? node.id : ''} disabled={sending || !nodes.length} onChange={e => {
          const nextNode = nodes.find(row => row.id === e.currentTarget.value);
          if (!nextNode) return;
          const nextAdapter = nextNode.adapters.find(a => a.id === adapterId && a.online !== false)
            ?? nextNode.adapters.find(a => a.online !== false) ?? nextNode.adapters[0];
          onChange({ nodeId: nextNode.id, adapterId: nextAdapter?.id ?? '', threadId: '', workspaceId: '', raceMeta: undefined });
        }}>
          {!node && <option value="" disabled>{t('splitTargetMissingOption', { id: pane.nodeId || '?' })}</option>}
          {nodes.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}
        </select>
        <select aria-label={t('engine')} value={agent ? agent.id : ''} disabled={sending || !node?.adapters.length} onChange={e => {
          onChange({ adapterId: e.currentTarget.value, threadId: '', workspaceId: '', raceMeta: undefined });
        }}>
          {!agent && <option value="" disabled>{t('splitTargetMissingOption', { id: pane.adapterId || '?' })}</option>}
          {(node?.adapters ?? []).map(entry =>
            <option key={entry.id} value={entry.id}>{agentDisplay(entry.id, entry.display_name)}</option>)}
        </select>
        <select class="cmd-split-thread" aria-label={t('threadInfo')} value={pane.threadId} disabled={sending || targetMissing || !threadsReady} onChange={e => {
          const nextThread = e.currentTarget.value;
          const keepRace = pane.raceMeta && nextThread === pane.threadId ? pane.raceMeta : undefined;
          onChange({ threadId: nextThread, workspaceId: nextThread ? '' : pane.workspaceId, raceMeta: keepRace });
        }}>
          <option value="">{!targetMissing && !threadsReady ? t('loadingThreads') : t('paletteNew')}</option>
          {!targetMissing && !hasCurrentInList && <option value={pane.threadId}>{currentTitle}</option>}
          {threads.map(row => <option key={row.id} value={row.id}>{row.title || t('untitled')}</option>)}
        </select>
      </div>
      <div class="cmd-split-tools">
        <span class="badge cmd-focus-badge" aria-hidden={!focused}>{t('splitFocused')}</span>
        {!targetMissing && activeWorkspaceId && !pane.raceMeta && <button type="button" class="war-mini-btn" onClick={() => openDiff()}>{t('raceDiff')}</button>}
        {!targetMissing && pane.threadId && !demo && <button type="button" class="cmd-icon-btn" title={blockHint || t('handoffTitle')} aria-label={t('handoffTitle')}
          disabled={blocked} onClick={() => onOpenHandoff({
            paneId: pane.paneId,
            nodeId,
            adapterId,
            threadId: pane.threadId,
            workspaceId: activeWorkspaceId || undefined,
            workspaceName: activeWorkspace?.name,
            title: live.detail?.title || listedThread?.title,
          })}><ArrowLeftRight size={14}/></button>}
        <button type="button" class="cmd-icon-btn" title={targetMissing ? offlineHint : t('refreshThreads')} aria-label={t('refreshThreads')}
          disabled={targetMissing} onClick={() => setRefreshTick(n => n + 1)}><RefreshCw size={14}/></button>
        <span class="cmd-badge" data-online={!unavailable}>
          {unavailable ? t('cmdOffline') : running ? t('running') : (health?.online ?? agent?.online) === true ? t('cmdOnline') : t('unconfirmed')}
        </span>
        {canClose && <button type="button" class="cmd-icon-btn" title={sending ? t('splitPaneBusy') : t('splitClosePane')} aria-label={t('splitClosePane')}
          disabled={sending} onClick={onClose}><X size={15}/></button>}
      </div>
    </header>
    {!targetMissing && pane.raceMeta && !demo && <RaceBar
      key={JSON.stringify([target.node, target.adapter, pane.raceMeta.taskId, activeWorkspaceId || pane.raceMeta.parentWorkspaceId])}
      target={target} workspaceId={activeWorkspaceId || pane.raceMeta.parentWorkspaceId}
      raceMeta={pane.raceMeta} disabled={gitDisabled} epoch={epoch} onDiff={() => openDiff()}
      onNotice={msg => { setPaneNotice(msg); onNotice(msg); }} onError={setActionError}
      onCleaned={msg => {
        onNotice(msg);
        setRefreshTick(n => n + 1);
        onChange({ threadId: '', workspaceId: '', raceMeta: undefined });
      }}/>}
    <div class="cmd-turns" ref={feed} onLoadCapture={scrollToEnd} onScroll={e => {
      const box = e.currentTarget;
      pinned.current = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    }}>
      {targetMissing ? <div class="cmd-empty" role="status">
        <p>{t('splitTargetUnavailable')}</p>
      </div> : <>
        {(listError || detailError || workspaceError) && <div class="cmd-alert">
          <span role="alert">{/^(?:(?:agent|adapter|node|codex)[_ -])?offline$/i.test((detailError || listError || workspaceError).trim())
            ? offlineHint : detailError || listError || workspaceError}</span>
          <button type="button" aria-label={t('retry')} onClick={() => setRefreshTick(n => n + 1)}><RefreshCw size={13}/></button>
        </div>}
        {loading && !live.detail && <p class="cmd-caption">{t('reading')}</p>}
        {!earlier.length && !rows.length && !loading && !detailError && <div class="cmd-empty">
          <p>{t('splitEmpty')}</p>
          {!pane.threadId && <label class="cmd-project">
            <FolderKanban size={15}/><span>{t('existingProject')}</span>
            <select aria-label={t('pickProject')} value={workspaceMissing ? '' : pickedWorkspace} disabled={sending || !workspacesReady || (!!draftTree && !workspaceMissing)}
              onChange={e => {
                if (workspaceMissing) { updateCreated(undefined); updateTreeTask(undefined); }
                onChange({ workspaceId: e.currentTarget.value });
              }}>
              {workspaceMissing
                ? <option value="" disabled>{t('splitTargetMissingOption', { id: pane.workspaceId })}</option>
                : <option value="">{!workspacesReady ? t('handoffLoadingWorkspaces') : workspaces.length ? t('defaultWorkspace') : t('noProjects')}</option>}
              {workspaces.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
            </select>
          </label>}
        </div>}
        {earlier.map((msg, i) => renderMessage(msg, i))}
        {rows.map((msg, i) => renderMessage(msg, earlier.length + i, running && i === rows.length - 1))}
        <Artifacts artifacts={artifacts} node={nodeId} preview={artifact.open}/>
        {live.approvals.map(approval => <ApprovalView key={approval.request_id} approval={approval} busy={blocked} busyHint={blockHint}
          confirm={adapterId === 'pi-rpc'} answer={decision => void handleApproval(approval, decision)}/>)}
        {live.error && <div class="cmd-alert"><span role="alert">{live.error}</span></div>}
      </>}
    </div>
    <div class="cmd-dock">
      {paneNotice && <div class="cmd-alert">
        <span role="status">{paneNotice}</span>
        <button type="button" aria-label={t('dismiss')} onClick={() => setPaneNotice('')}><X size={14}/></button>
      </div>}
      {workspaceMissing && <div class="cmd-alert">
        <span role="alert">{t('splitWorkspaceUnavailable')}</span>
      </div>}
      {hint && <div class="cmd-alert">
        <span role="status">{hint}</span>
        {(repo?.error || repo?.unborn) && <button type="button" aria-label={t('retry')} onClick={retryRepo}><RefreshCw size={13}/></button>}
      </div>}
      {actionError && <div class="cmd-alert">
        <span role="alert">{actionError}</span>
        <button type="button" aria-label={t('dismiss')} onClick={() => setActionError('')}><X size={14}/></button>
      </div>}
      {showIsolation && <div class="cmd-turn-tools">
        <label class="cmd-isolate">
          <input type="checkbox" role="switch" checked={isolated} disabled={blocked || !!draftTree}
            onChange={e => onSetIsolated(e.currentTarget.checked)}/>{t('isolatedWorktree')}
        </label>
        {draftTree && <span class="badge" title={draftTree.branch}>{draftTree.branch}</span>}
      </div>}
      <form onSubmit={e => { e.preventDefault(); void send(); }}>
        <div class="cmd-input-wrap" style={{ minWidth: 0 }}>
          <div class="cmd-input-mirror" aria-hidden="true">{draft ? draft + (draft.endsWith('\n') ? ' ' : '') : placeholder}</div>
          <textarea ref={composer} rows={1} wrap="soft" title={inputHint}
            style={{ minWidth: 0, maxWidth: '100%', overflowX: 'hidden', overflowWrap: 'anywhere', whiteSpace: 'pre-wrap' }} value={draft} aria-label={t('prompt')}
            placeholder={placeholder}
            aria-describedby={restart ? restartHintId : undefined}
            disabled={blocked || (running && !steer)}
            onInput={e => updateDraft(e.currentTarget.value)}
            onKeyDown={e => {
              if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.isComposing) { e.preventDefault(); void send(); }
            }}/>
        </div>
        <div class="compose-actions row">
          {running && <button type="button" class="cmd-stop" aria-label={t('stopTurn')} title={canControl ? t('stop') : blockHint || t('readFirst')}
            disabled={!canControl} onClick={() => void stop()}><Square size={15}/></button>}
          <button type="submit" aria-label={running ? t('steer') : t('send')} title={!canSend ? sendHint : running ? t('steer') : t('send')}
            disabled={!canSend}><ArrowUp size={18}/></button>
        </div>
      </form>
      {restart && <small id={restartHintId} class="cmd-effort-hint">{t('restartHint')}</small>}
    </div>
    {artifact.modal}
  </article>;
}
