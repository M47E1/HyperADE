import type { ComponentType } from 'preact';
import { useCallback, useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import { deleteWorktree, type Worktree } from '../commanderOpsApi';
import type { HandoffSource } from '../handoffApi';
import { t } from '../i18n';
import { Square, X } from '../icons';
import { ArrowLeftRight, ArrowUp, FolderKanban, RefreshCw } from '../IconsExtra';
import { Artifacts, useArtifactPreview } from '../ReplyArtifacts';
import { answerApproval, readAgent, readGitSummary, readThreads, readWorkspaces, startTurn, turnConflict } from '../routeApi';
import { matchesPaneEvent, type RaceMeta, type SplitPaneState } from '../splitHelpers';
import {
  beginWrite, controlSelectedTurn, dismissApproval, eventVersion, getCommanderBusy,
  getListRevision, getState, getThreadState, observeThreadList, observedRunning,
  refreshThread, saveReceipt, setCommanderBusy, threadKey, useStore, type KnownNode,
} from '../state';
import { agentDisplay, spriteFamily, type AgentHealth, type AgentTarget, type Approval, type ApprovalDecision, type Message, type Thread, type Workspace } from '../types';
import { Modal, Notice } from '../ui';
import { checkpointSeq, finalProjection, MessageBlocks, splitHistory, turnMessages, type DiffRequest } from './MessageBlocks';

const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');

export interface SplitDiffRequest {
  target: AgentTarget;
  workspaceId: string;
  workspaceName?: string;
  root?: string;
  primaryId?: string;
  thread: string;
  tree?: Worktree;
  request?: DiffRequest;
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
  const [cleanOpen, setCleanOpen] = useState(false);
  const [dirtyPaths, setDirtyPaths] = useState<string[]>();
  const [modalError, setModalError] = useState('');
  const locked = disabled || Boolean(busy);

  async function requestMerge() {
    if (locked) return;
    setBusy('merge');
    setModalError('');
    try {
      const summary = await readGitSummary(target, raceMeta.parentWorkspaceId, AbortSignal.timeout(10_000));
      if (!summary.branch) {
        onError(t('diffNoPrimary'));
        return;
      }
      setMergeTargetBranch(summary.branch);
    } catch (err) {
      onError(errorText(err));
    } finally {
      setBusy('');
    }
  }

  async function confirmMerge() {
    if (!mergeTargetBranch || locked) return;
    setBusy('merge');
    setModalError('');
    setCommanderBusy(epoch, target, 'git');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      const { gitActions } = await import('../gitActionsApi');
      await gitActions(target, workspaceId).merge(raceMeta.branch, mergeTargetBranch);
      const branch = mergeTargetBranch;
      setMergeTargetBranch('');
      onNotice(t('raceMerged', { branch: raceMeta.branch, target: branch }));
    } catch (err) {
      if (err instanceof ApiError && err.status === 409 && err.code === 'merge_conflict') {
        setModalError(t('diffConflict'));
      } else if (err instanceof ApiError && err.status === 403) {
        setModalError(t('desktopGitOnly'));
      } else {
        setModalError(errorText(err));
      }
    } finally {
      end?.();
      setCommanderBusy(epoch, target);
      setBusy('');
    }
  }

  async function confirmClean() {
    if (locked) return;
    setBusy('clean');
    setModalError('');
    setCommanderBusy(epoch, target, 'git');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      // Never force-delete from Fan-out cleanup (force = false -> force=0).
      const result = await deleteWorktree(target, raceMeta.parentWorkspaceId, raceMeta.taskId, false, false);
      if (!result?.ok) throw new Error(t('worktreeAck'));
      setCleanOpen(false);
      setDirtyPaths(undefined);
      onCleaned(t('raceCleaned', { branch: raceMeta.branch }));
    } catch (err) {
      if (err instanceof ApiError && err.status === 409 && err.code === 'dirty_worktree') {
        setDirtyPaths((err.data?.dirty_paths ?? []).slice(0, 50));
      } else if (err instanceof ApiError && err.status === 403) {
        setModalError(t('desktopGitOnly'));
      } else {
        setModalError(errorText(err));
      }
    } finally {
      end?.();
      setCommanderBusy(epoch, target);
      setBusy('');
    }
  }

  return <>
    <div class="cmd-race-bar">
      <code title={raceMeta.branch}>{raceMeta.branch}</code>
      <div class="row cmd-race-actions">
        <button type="button" class="war-mini-btn" disabled={Boolean(busy)} onClick={onDiff}>{t('raceDiff')}</button>
        <button type="button" class="war-mini-btn" disabled={locked} onClick={() => void requestMerge()}>{t('raceMerge')}</button>
        <button type="button" class="war-mini-btn" disabled={locked} onClick={() => {
          setModalError('');
          setDirtyPaths(undefined);
          setCleanOpen(true);
        }}>{t('raceClean')}</button>
      </div>
    </div>
    {mergeTargetBranch && <Modal title={t('raceMerge')} busy={busy === 'merge'} close={() => setMergeTargetBranch('')}>
      <div class="stack">
        <p>{t('diffMergeConfirm', { branch: raceMeta.branch, target: mergeTargetBranch })}</p>
        {modalError && <Notice error>{modalError}</Notice>}
        <div class="row wrap spread">
          <button type="button" disabled={busy === 'merge'} onClick={() => setMergeTargetBranch('')}>{t('cancel')}</button>
          <button type="button" class="primary" disabled={locked} onClick={() => void confirmMerge()}>{t('raceMerge')}</button>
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
          <button type="button" disabled={busy === 'clean'} onClick={() => setCleanOpen(false)}>
            {dirtyPaths ? t('close') : t('cancel')}
          </button>
          {!dirtyPaths && <button type="button" class="primary" disabled={locked} onClick={() => void confirmClean()}>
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
  confirm?: boolean;
  answer: (decision: ApprovalDecision) => void;
};

export default function SplitAgentPane({
  pane, epoch, focused, canClose, nodes, demo, ApprovalView,
  onFocus, onChange, onClose, onOpenDiff, onNotice, onOpenHandoff,
}: {
  pane: SplitPaneState;
  epoch: number;
  focused: boolean;
  canClose: boolean;
  nodes: KnownNode[];
  demo: boolean;
  ApprovalView: ComponentType<ApprovalViewProps>;
  onFocus: () => void;
  onChange: (patch: Partial<SplitPaneState>) => void;
  onClose: () => void;
  onOpenDiff: (req: SplitDiffRequest) => void;
  onNotice: (message: string) => void;
  onOpenHandoff: (source: HandoffSource) => void;
}) {
  const node = nodes.find(row => row.id === pane.nodeId) ?? nodes[0];
  const nodeId = node?.id ?? pane.nodeId;
  const agent = node?.adapters.find(entry => entry.id === pane.adapterId) ?? node?.adapters[0];
  const adapterId = agent?.id ?? pane.adapterId;
  const target = useMemo<AgentTarget>(() => ({ node: nodeId, adapter: adapterId }), [nodeId, adapterId]);
  const identity = useMemo(() => ({ nodeId, adapterId, threadId: pane.threadId }), [nodeId, adapterId, pane.threadId]);
  const key = threadKey(target, pane.threadId);

  // Strictly scope live state & running flags to this pane's (nodeId, adapterId, threadId) triple.
  const live = useStore(state => {
    if (!matchesPaneEvent(identity, { node_id: target.node, adapter_id: target.adapter, thread_id: pane.threadId })) {
      return getThreadState(state, '');
    }
    return getThreadState(state, key);
  });
  const knownRunning = useStore(state => (pane.threadId ? observedRunning(state, key) : false));
  const recovery = useStore(state => state.recovery);
  const listRevision = useStore(state => getListRevision(state, target));
  const busy = useStore(state => getCommanderBusy(state, target));

  const [threads, setThreads] = useState<Thread[]>([]);
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [health, setHealth] = useState<AgentHealth>();
  const [loading, setLoading] = useState(false);
  const [listError, setListError] = useState('');
  const [detailError, setDetailError] = useState('');
  const [actionError, setActionError] = useState('');
  const [paneNotice, setPaneNotice] = useState('');
  const [refreshTick, setRefreshTick] = useState(0);
  const [draft, setDraft] = useState('');
  const [sending, setSending] = useState(false);
  const retryId = useRef<{ context: string; id: string; seq?: number }>();
  const feed = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const artifact = useArtifactPreview(nodeId);

  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;

  // Follow adapter-issued thread ID redirects without touching global selection.
  useEffect(() => {
    if (live.redirect && live.redirect !== pane.threadId) {
      onChangeRef.current({ threadId: live.redirect });
    }
  }, [live.redirect, pane.threadId]);

  useEffect(() => {
    if (!nodeId || !adapterId) return;
    const abort = new AbortController();
    void readWorkspaces(target, abort.signal).then(rows => { if (!abort.signal.aborted) setWorkspaces(rows); }).catch(() => {});
    void readAgent(target, abort.signal).then(value => { if (!abort.signal.aborted) setHealth(value); }).catch(() => {});
    return () => abort.abort();
  }, [target, recovery, refreshTick, nodeId, adapterId]);

  useEffect(() => {
    if (!nodeId || !adapterId) return;
    const abort = new AbortController();
    setListError('');
    const readAt = eventVersion();
    void readThreads(target, abort.signal)
      .then(result => {
        if (abort.signal.aborted) return;
        setThreads(result.threads);
        observeThreadList(target, result.threads, readAt, epoch);
      })
      .catch(err => { if (!abort.signal.aborted) setListError(errorText(err)); });
    return () => abort.abort();
  }, [target, listRevision, recovery, refreshTick, epoch, nodeId, adapterId]);

  useEffect(() => {
    pinned.current = true;
    retryId.current = undefined;
    setDraft('');
    setActionError('');
    setPaneNotice('');
    setDetailError('');
  }, [key]);

  useEffect(() => {
    if (!pane.threadId || !nodeId || !adapterId) { setLoading(false); return; }
    const abort = new AbortController();
    setLoading(true);
    void refreshThread(target, pane.threadId, epoch, abort.signal)
      .catch(err => { if (!abort.signal.aborted) setDetailError(errorText(err)); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [key, live.revision, recovery, refreshTick, epoch, pane.threadId, target, nodeId, adapterId]);

  const links = useMemo(() => new Map(), [key]);
  const seq = checkpointSeq(live);
  const confirmed = finalProjection(live) ? seq : undefined;
  const { earlier, tail } = useMemo(
    () => splitHistory(live.detail?.messages, links, confirmed, live.prompt),
    [live.detail?.messages, links, confirmed, live.prompt],
  );
  const rows = useMemo(() => turnMessages(tail, live), [tail, live]);
  const artifacts = useMemo(
    () => [...new Map([...(live.detail?.artifacts ?? []), ...live.artifacts].map(row => [row.url, row])).values()],
    [live.detail?.artifacts, live.artifacts],
  );

  useEffect(() => {
    const box = feed.current;
    if (pinned.current && box) box.scrollTop = box.scrollHeight;
  }, [earlier.length, rows, live.approvals.length]);

  const label = agentDisplay(adapterId, agent?.display_name);
  const accent = spriteFamily(adapterId)[1];
  const running = Boolean(pane.threadId && knownRunning);
  const capabilities = { ...agent?.capabilities, ...health?.capabilities };
  const steer = running && capabilities.steer === true;
  const unavailable = !node || node.online === false || (agent?.online ?? health?.online) === false;
  const blocked = sending || Boolean(busy) || unavailable;
  const canControl = running && !blocked && Boolean(live.detail);
  const listedThread = threads.find(row => row.id === pane.threadId);
  const activeWorkspaceId = pane.threadId
    ? (live.detail?.workspace_id || listedThread?.workspace_id || pane.workspaceId || '')
    : (pane.workspaceId || '');
  const activeWorkspace = workspaces.find(w => w.id === activeWorkspaceId);
  const canSend = !blocked && Boolean(draft.trim()) && (running ? steer && canControl : (!pane.threadId || Boolean(live.detail)));
  const gitDisabled = blocked || running || demo || (pane.threadId !== '' && !live.detail);

  const openDiff = useCallback((request: DiffRequest = {}) => {
    if (!activeWorkspaceId) return;
    onOpenDiff({
      target,
      workspaceId: activeWorkspaceId,
      workspaceName: activeWorkspace?.name,
      root: activeWorkspace?.path,
      primaryId: pane.raceMeta?.parentWorkspaceId,
      thread: pane.threadId,
      tree: pane.raceMeta ? { task_id: pane.raceMeta.taskId, branch: pane.raceMeta.branch } : undefined,
      request,
    });
  }, [activeWorkspaceId, activeWorkspace?.name, activeWorkspace?.path, onOpenDiff, pane.raceMeta, pane.threadId, target]);

  async function send() {
    if (!canSend || !nodeId || !adapterId) return;
    const text = draft.trim();
    pinned.current = true;
    setSending(true);
    setActionError('');
    setCommanderBusy(epoch, target, running ? 'steer' : 'send');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      if (running) {
        await controlSelectedTurn(target, pane.threadId, 'steer', text);
        await refreshThread(target, pane.threadId, epoch, AbortSignal.timeout(10_000));
      } else {
        const body = {
          prompt: text,
          thread_id: pane.threadId || undefined,
          workspace_id: activeWorkspaceId || undefined,
        };
        const context = JSON.stringify(body);
        if (retryId.current?.context !== context) {
          const latest = getThreadState(getState(), key);
          retryId.current = { context, id: newId(), seq: pane.threadId ? (latest.detail?.turn_seq ?? latest.turnSeq) : undefined };
        }
        const readAt = eventVersion();
        const receipt = await startTurn(target, { ...body, request_id: retryId.current.id, expected_turn_seq: retryId.current.seq });
        if (!receipt?.thread_id) throw new Error(t('retryId'));
        if (getState().epoch !== epoch) return;
        const id = saveReceipt(target, receipt, text, retryId.current.id, readAt);
        if (id !== pane.threadId) onChange({ threadId: id });
      }
      retryId.current = undefined;
      setDraft('');
    } catch (err) {
      const conflict = turnConflict(err);
      setActionError(conflict || errorText(err));
      if (conflict) retryId.current = undefined;
    } finally {
      end?.();
      setCommanderBusy(epoch, target);
      setSending(false);
    }
  }

  async function stop() {
    if (!canControl) return;
    setActionError('');
    setCommanderBusy(epoch, target, 'stop');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      await controlSelectedTurn(target, pane.threadId, 'stop');
      await refreshThread(target, pane.threadId, epoch, AbortSignal.timeout(10_000));
    } catch (err) {
      setActionError(turnConflict(err) || errorText(err));
    } finally {
      end?.();
      setCommanderBusy(epoch, target);
    }
  }

  async function handleApproval(approval: Approval, decision: ApprovalDecision) {
    if (blocked || !pane.threadId) return;
    setActionError('');
    setCommanderBusy(epoch, target, 'approval');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      await answerApproval(target, pane.threadId, approval.request_id, decision);
      dismissApproval(key, approval.request_id, epoch);
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      end?.();
      setCommanderBusy(epoch, target);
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
        <select aria-label={t('machine')} value={nodeId} disabled={sending} onChange={e => {
          const nextNode = nodes.find(row => row.id === e.currentTarget.value);
          if (!nextNode) return;
          const nextAdapter = nextNode.adapters.find(a => a.id === adapterId && a.online !== false)
            ?? nextNode.adapters.find(a => a.online !== false) ?? nextNode.adapters[0];
          onChange({ nodeId: nextNode.id, adapterId: nextAdapter?.id ?? '', threadId: '', workspaceId: '', raceMeta: undefined });
        }}>
          {nodes.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}
        </select>
        <select aria-label={t('engine')} value={adapterId} disabled={sending || !node?.adapters.length} onChange={e => {
          onChange({ adapterId: e.currentTarget.value, threadId: '', workspaceId: '', raceMeta: undefined });
        }}>
          {(node?.adapters ?? []).map(entry =>
            <option key={entry.id} value={entry.id}>{agentDisplay(entry.id, entry.display_name)}</option>)}
        </select>
        <select class="cmd-split-thread" aria-label={t('threadInfo')} value={pane.threadId} disabled={sending} onChange={e => {
          const nextThread = e.currentTarget.value;
          const keepRace = pane.raceMeta && nextThread === pane.threadId ? pane.raceMeta : undefined;
          onChange({ threadId: nextThread, workspaceId: nextThread ? '' : pane.workspaceId, raceMeta: keepRace });
        }}>
          <option value="">{t('paletteNew')}</option>
          {!hasCurrentInList && <option value={pane.threadId}>{currentTitle}</option>}
          {threads.map(row => <option key={row.id} value={row.id}>{row.title || t('untitled')}</option>)}
        </select>
      </div>
      <div class="cmd-split-tools">
        {focused && <span class="badge">{t('splitFocused')}</span>}
        {activeWorkspaceId && !pane.raceMeta && <button type="button" class="war-mini-btn" onClick={() => openDiff()}>{t('raceDiff')}</button>}
        {pane.threadId && !demo && <button type="button" class="cmd-icon-btn" title={t('handoffTitle')} aria-label={t('handoffTitle')}
          disabled={blocked} onClick={() => onOpenHandoff({
            paneId: pane.paneId,
            nodeId,
            adapterId,
            threadId: pane.threadId,
            workspaceId: activeWorkspaceId || undefined,
            workspaceName: activeWorkspace?.name,
            title: live.detail?.title || listedThread?.title,
          })}><ArrowLeftRight size={14}/></button>}
        <button type="button" class="cmd-icon-btn" title={t('refreshThreads')} aria-label={t('refreshThreads')}
          onClick={() => setRefreshTick(n => n + 1)}><RefreshCw size={14}/></button>
        <span class="cmd-badge" data-online={!unavailable}>
          {unavailable ? t('offline') : running ? t('running') : (health?.online ?? agent?.online) === true ? t('online') : t('unconfirmed')}
        </span>
        {canClose && <button type="button" class="cmd-icon-btn" title={t('splitClosePane')} aria-label={t('splitClosePane')}
          onClick={onClose}><X size={15}/></button>}
      </div>
    </header>
    {pane.raceMeta && !demo && <RaceBar target={target} workspaceId={activeWorkspaceId || pane.raceMeta.parentWorkspaceId}
      raceMeta={pane.raceMeta} disabled={gitDisabled} epoch={epoch} onDiff={() => openDiff()}
      onNotice={msg => { setPaneNotice(msg); onNotice(msg); }} onError={setActionError}
      onCleaned={msg => {
        onNotice(msg);
        setRefreshTick(n => n + 1);
        onChange({ threadId: '', workspaceId: '', raceMeta: undefined });
      }}/>}
    <div class="cmd-turns" ref={feed} onScroll={e => {
      const box = e.currentTarget;
      pinned.current = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    }}>
      {(listError || detailError) && <div class="cmd-alert">
        <span role="alert">{detailError || listError}</span>
        <button type="button" aria-label={t('retry')} onClick={() => setRefreshTick(n => n + 1)}><RefreshCw size={13}/></button>
      </div>}
      {loading && !live.detail && <p class="cmd-caption">{t('reading')}</p>}
      {!earlier.length && !rows.length && !loading && !detailError && <div class="cmd-empty">
        <p>{t('splitEmpty')}</p>
        {!pane.threadId && <label class="cmd-project">
          <FolderKanban size={15}/><span>{t('existingProject')}</span>
          <select aria-label={t('pickProject')} value={pane.workspaceId} disabled={sending}
            onChange={e => onChange({ workspaceId: e.currentTarget.value })}>
            <option value="">{workspaces.length ? t('defaultWorkspace') : t('noProjects')}</option>
            {workspaces.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
          </select>
        </label>}
      </div>}
      {earlier.map((msg, i) => renderMessage(msg, i))}
      {rows.map((msg, i) => renderMessage(msg, earlier.length + i, running && i === rows.length - 1))}
      <Artifacts artifacts={artifacts} node={nodeId} preview={artifact.open}/>
      {live.approvals.map(approval => <ApprovalView key={approval.request_id} approval={approval} busy={blocked}
        confirm={adapterId === 'pi-rpc'} answer={decision => void handleApproval(approval, decision)}/>)}
      {live.error && <div class="cmd-alert"><span role="alert">{live.error}</span></div>}
    </div>
    <div class="cmd-dock">
      {paneNotice && <div class="cmd-alert">
        <span role="status">{paneNotice}</span>
        <button type="button" aria-label={t('dismiss')} onClick={() => setPaneNotice('')}><X size={14}/></button>
      </div>}
      {actionError && <div class="cmd-alert">
        <span role="alert">{actionError}</span>
        <button type="button" aria-label={t('dismiss')} onClick={() => setActionError('')}><X size={14}/></button>
      </div>}
      <form onSubmit={e => { e.preventDefault(); void send(); }}>
        <div class="cmd-input-wrap">
          <div class="cmd-input-mirror" aria-hidden="true">{(draft || ' ') + (draft.endsWith('\n') ? ' ' : '')}</div>
          <textarea rows={1} value={draft} aria-label={t('prompt')}
            placeholder={running ? (steer ? t('steerHint') : t('noSteer')) : t('sendHint', { node: node?.name ?? nodeId, label })}
            disabled={blocked || (running && !steer)}
            onInput={e => setDraft(e.currentTarget.value)}
            onKeyDown={e => {
              if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.isComposing) { e.preventDefault(); void send(); }
            }}/>
        </div>
        <div class="compose-actions row">
          {running && <button type="button" class="cmd-stop" aria-label={t('stopTurn')} title={t('stop')}
            disabled={!canControl} onClick={() => void stop()}><Square size={15}/></button>}
          <button type="submit" aria-label={running ? t('steer') : t('send')} title={running ? t('steer') : t('send')}
            disabled={!canSend}><ArrowUp size={18}/></button>
        </div>
      </form>
    </div>
    {artifact.modal}
  </article>;
}
