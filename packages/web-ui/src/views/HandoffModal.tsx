import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import {
  applyHandoff, eligibleHostNodes, formatPatchSummary, HANDOFF_MAX_NEXT_CHARS,
  handoffErrorMessage, parseHandoffLines, prepareHandoff, sliceCodePoints,
  type HandoffPrepareResponse, type HandoffSource,
} from '../handoffApi';
import { t } from '../i18n';
import { readWorkspaces } from '../routeApi';
import { beginWrite, getState, useStore } from '../state';
import { agentDisplay, type Workspace } from '../types';
import { Modal, Notice } from '../ui';

export interface HandoffCompleted {
  paneId: string;
  nodeId: string;
  adapterId: string;
  workspaceId: string;
  threadId: string;
  warnings: string[];
}

function defaultAdapterFor(
  adapters: { id: string; online?: boolean }[],
  preferDifferent?: string,
) {
  if (preferDifferent) {
    const otherOnline = adapters.find(a => a.id !== preferDifferent && a.online !== false);
    if (otherOnline) return otherOnline.id;
    const other = adapters.find(a => a.id !== preferDifferent);
    if (other) return other.id;
  }
  return adapters.find(a => a.online !== false)?.id ?? adapters[0]?.id ?? '';
}

export default function HandoffModal({ source, epoch, close, onComplete }: {
  source: HandoffSource;
  epoch: number;
  close: () => void;
  onComplete: (result: HandoffCompleted) => void;
}) {
  const nodes = useStore(state => state.nodes);
  const selfId = useStore(state => state.mesh?.self?.id);
  const demo = useStore(state => state.demo);
  const hosts = useMemo(() => {
    if (demo) return [];
    // Filter before both preferred and default selection so neither can pick an offline quota target.
    const candidates = source.preferredAdapterId
      ? nodes.map(node => ({ ...node, adapters: node.adapters.filter(a => a.online !== false) })) : nodes;
    return eligibleHostNodes(candidates, selfId);
  }, [nodes, selfId, demo, source.preferredAdapterId]);

  const initialNode = useMemo(() => hosts.find(h => h.id === source.nodeId) ?? hosts[0], [hosts, source.nodeId]);
  const [targetNodeId, setTargetNodeId] = useState(() => initialNode?.id ?? '');
  const selectedNode = useMemo(() => hosts.find(h => h.id === targetNodeId) ?? hosts[0], [hosts, targetNodeId]);
  const preferred = (host?: typeof selectedNode) => host?.adapters.find(a => a.id === source.preferredAdapterId)?.id;
  const initialAdapter = (host?: typeof selectedNode) => preferred(host) ??
    (host ? defaultAdapterFor(host.adapters, host.id === source.nodeId ? source.adapterId : undefined) : '');
  const [targetAdapterId, setTargetAdapterId] = useState(() => initialAdapter(selectedNode));
  const pickedAdapter = useRef(false);
  const [wsState, setWsState] = useState<{ scope: string; rows: Workspace[]; ready: boolean }>(
    () => ({ scope: '', rows: [], ready: false }),
  );
  const [wsLoading, setWsLoading] = useState(false);
  const [wsError, setWsError] = useState('');
  const [targetWorkspaceId, setTargetWorkspaceId] = useState('');
  const [useWorktree, setUseWorktree] = useState(true);
  const [includePatch, setIncludePatch] = useState(true);

  const [doneText, setDoneText] = useState('');
  const [nextStep, setNextStep] = useState(() =>
    source.title?.trim() ? t('handoffDefaultNext', { title: source.title.trim() }) : t('handoffDefaultNextPlain'),
  );
  const [questionsText, setQuestionsText] = useState('');
  const [constraintsText, setConstraintsText] = useState('');

  const [prepared, setPrepared] = useState<HandoffPrepareResponse>();
  const [stale, setStale] = useState(false);
  const [preparing, setPreparing] = useState(false);
  const [applying, setApplying] = useState(false);
  const [error, setError] = useState('');
  const [mismatchScope, setMismatchScope] = useState('');
  const [allowMismatch, setAllowMismatch] = useState(false);
  const prepareAbort = useRef<AbortController>();
  const didAutoPrepare = useRef(false);
  const inFlightRef = useRef(false);
  const mountedRef = useRef(true);
  const epochRef = useRef(epoch);
  epochRef.current = epoch;
  const onCompleteRef = useRef(onComplete);
  onCompleteRef.current = onComplete;

  const targetKey = targetNodeId && targetAdapterId ? JSON.stringify([targetNodeId, targetAdapterId]) : '';
  const workspaces = wsState.scope === targetKey ? wsState.rows : [];
  const wsReady = Boolean(targetKey) && wsState.scope === targetKey && wsState.ready && !wsLoading;
  const canReuseWorkspace = Boolean(
    source.nodeId && targetNodeId && source.nodeId === targetNodeId &&
    source.workspaceId && targetWorkspaceId && source.workspaceId === targetWorkspaceId,
  );
  const effectiveUseWorktree = canReuseWorkspace ? useWorktree : true;
  const applyScope = prepared
    ? JSON.stringify([prepared.handoff.handoff_id, prepared.handoff.patch_sha256 ?? '', targetNodeId, targetAdapterId, targetWorkspaceId, effectiveUseWorktree])
    : '';
  const mismatch = Boolean(applyScope) && mismatchScope === applyScope;

  useEffect(() => {
    if (!canReuseWorkspace && !useWorktree) setUseWorktree(true);
  }, [canReuseWorkspace, useWorktree]);

  useEffect(() => {
    if (!mismatch && allowMismatch) setAllowMismatch(false);
  }, [mismatch, allowMismatch]);

  // Keep target selection valid if the mesh updates while the modal is open.
  useEffect(() => {
    if (!selectedNode) {
      if (targetNodeId) setTargetNodeId('');
      if (targetAdapterId) setTargetAdapterId('');
      return;
    }
    const changedNode = selectedNode.id !== targetNodeId;
    if (changedNode) setTargetNodeId(selectedNode.id);
    const suggestion = preferred(selectedNode);
    if (changedNode || !selectedNode.adapters.some(a => a.id === targetAdapterId) ||
        (!pickedAdapter.current && suggestion && suggestion !== targetAdapterId)) {
      pickedAdapter.current = false;
      setTargetAdapterId(initialAdapter(selectedNode));
      setTargetWorkspaceId('');
      setWsState({ scope: '', rows: [], ready: false });
      setMismatchScope('');
      setAllowMismatch(false);
    }
  }, [selectedNode, targetNodeId, targetAdapterId, source.nodeId, source.adapterId, source.preferredAdapterId]);

  useEffect(() => {
    setMismatchScope('');
    setAllowMismatch(false);
    setTargetWorkspaceId('');
    setWsError('');
    if (!targetNodeId || !targetAdapterId || demo) {
      setWsState({ scope: '', rows: [], ready: false });
      setWsLoading(false);
      return;
    }
    const scope = JSON.stringify([targetNodeId, targetAdapterId]);
    const abort = new AbortController();
    setWsState({ scope, rows: [], ready: false });
    setWsLoading(true);
    void readWorkspaces({ node: targetNodeId, adapter: targetAdapterId }, abort.signal)
      .then(rows => {
        if (abort.signal.aborted || !mountedRef.current || epochRef.current !== epoch) return;
        setWsState({ scope, rows, ready: true });
        const preferred =
          (targetNodeId === source.nodeId && source.workspaceId && rows.find(w => w.id === source.workspaceId)) ||
          (source.workspaceName && rows.find(w => w.name === source.workspaceName)) ||
          rows[0];
        setTargetWorkspaceId(preferred?.id ?? '');
      })
      .catch(err => {
        if (abort.signal.aborted || !mountedRef.current || epochRef.current !== epoch) return;
        setWsState({ scope, rows: [], ready: false });
        setTargetWorkspaceId('');
        setWsError(errorText(err));
      })
      .finally(() => { if (!abort.signal.aborted && mountedRef.current) setWsLoading(false); });
    return () => abort.abort();
  }, [targetNodeId, targetAdapterId, demo, epoch, source.nodeId, source.workspaceId, source.workspaceName]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      prepareAbort.current?.abort();
    };
  }, []);

  async function runPrepare(nextIncludePatch = includePatch) {
    if (demo) { setError(t('handoffErrForbidden')); return; }
    const step = sliceCodePoints(nextStep.trim(), HANDOFF_MAX_NEXT_CHARS);
    if (!step) { setError(t('handoffNextRequired')); return; }
    prepareAbort.current?.abort();
    const abort = prepareAbort.current = new AbortController();
    setPreparing(true);
    setError('');
    setMismatchScope('');
    setAllowMismatch(false);
    try {
      const result = await prepareHandoff({
        node_id: source.nodeId,
        adapter_id: source.adapterId,
        thread_id: source.threadId,
        workspace_id: source.workspaceId,
        done_items: parseHandoffLines(doneText),
        next_step: step,
        open_questions: parseHandoffLines(questionsText),
        constraints: parseHandoffLines(constraintsText),
        include_patch: nextIncludePatch,
      }, abort.signal);
      if (abort.signal.aborted || !mountedRef.current || epochRef.current !== epoch || getState().epoch !== epoch) return;
      setPrepared(result);
      setStale(false);
      // Reflect backend-redacted values in the editable inputs so the user inspects what will be sent.
      setDoneText(result.handoff.done_items.join('\n'));
      setNextStep(result.handoff.next_step);
      setQuestionsText(result.handoff.open_questions.join('\n'));
      setConstraintsText(result.handoff.constraints.join('\n'));
    } catch (err) {
      if (!abort.signal.aborted && mountedRef.current && epochRef.current === epoch) setError(handoffErrorMessage(err, 'prepare'));
    } finally {
      if (prepareAbort.current === abort && mountedRef.current) setPreparing(false);
    }
  }

  useEffect(() => {
    if (didAutoPrepare.current || demo || !hosts.length || !nextStep.trim()) return;
    didAutoPrepare.current = true;
    void runPrepare();
  }, [demo, hosts.length]);

  function markEdited() {
    if (prepared) setStale(true);
    setMismatchScope('');
    setAllowMismatch(false);
  }

  const targetValid = hosts.some(h => h.id === targetNodeId && h.adapters.some(a => a.id === targetAdapterId));
  const hasValidWorkspace = wsReady && Boolean(targetWorkspaceId) && workspaces.some(w => w.id === targetWorkspaceId);

  async function runApply() {
    if (inFlightRef.current || applying || preparing || wsLoading || demo) return;
    if (!targetValid || !hasValidWorkspace || !nextStep.trim()) return;
    if (mismatch && !allowMismatch) return;
    const reqEpoch = epoch;
    const reqPaneId = source.paneId;
    const reqNodeId = targetNodeId;
    const reqAdapterId = targetAdapterId;
    const reqWorkspaceId = targetWorkspaceId;
    let reqApplyScope = applyScope;
    let reqAllowMismatch = mismatch && allowMismatch ? true : undefined;
    const reqUseWorktree = canReuseWorkspace ? useWorktree : true;
    let reqPrepared = prepared;
    const needsPrepare = !reqPrepared || stale;
    inFlightRef.current = true;
    setApplying(true);
    setError('');
    let end: (() => void) | undefined;
    try {
      if (needsPrepare) {
        const step = sliceCodePoints(nextStep.trim(), HANDOFF_MAX_NEXT_CHARS);
        if (!step) { setError(t('handoffNextRequired')); return; }
        prepareAbort.current?.abort();
        const abort = prepareAbort.current = new AbortController();
        try {
          const fresh = await prepareHandoff({
            node_id: source.nodeId,
            adapter_id: source.adapterId,
            thread_id: source.threadId,
            workspace_id: source.workspaceId,
            done_items: parseHandoffLines(doneText),
            next_step: step,
            open_questions: parseHandoffLines(questionsText),
            constraints: parseHandoffLines(constraintsText),
            include_patch: includePatch,
          }, abort.signal);
          if (abort.signal.aborted || !mountedRef.current || epochRef.current !== reqEpoch || getState().epoch !== reqEpoch) return;
          setPrepared(fresh);
          setStale(false);
          setDoneText(fresh.handoff.done_items.join('\n'));
          setNextStep(fresh.handoff.next_step);
          setQuestionsText(fresh.handoff.open_questions.join('\n'));
          setConstraintsText(fresh.handoff.constraints.join('\n'));
          reqPrepared = fresh;
          reqApplyScope = JSON.stringify([
            fresh.handoff.handoff_id, fresh.handoff.patch_sha256 ?? '', reqNodeId, reqAdapterId, reqWorkspaceId, reqUseWorktree,
          ]);
          reqAllowMismatch = undefined;
        } catch (err) {
          if (!abort.signal.aborted && mountedRef.current && epochRef.current === reqEpoch) {
            setError(handoffErrorMessage(err, 'prepare'));
          }
          return;
        }
      }
      if (!reqPrepared) return;
      end = beginWrite(reqEpoch);
      const result = await applyHandoff({
        target_node_id: reqNodeId,
        adapter_id: reqAdapterId,
        workspace_id: reqWorkspaceId,
        handoff: reqPrepared.handoff,
        patch: reqPrepared.patch,
        use_worktree: reqUseWorktree,
        allow_base_mismatch: reqAllowMismatch,
      });
      if (!mountedRef.current || epochRef.current !== reqEpoch || getState().epoch !== reqEpoch) return;
      onCompleteRef.current({
        paneId: reqPaneId,
        nodeId: reqNodeId,
        adapterId: reqAdapterId,
        workspaceId: result.workspace_id,
        threadId: result.thread_id,
        warnings: Array.isArray(result.warnings) ? result.warnings : [],
      });
    } catch (err) {
      if (!mountedRef.current || epochRef.current !== reqEpoch || getState().epoch !== reqEpoch) return;
      if (err instanceof ApiError && err.status === 409 && err.code === 'repo_ref_mismatch') {
        setMismatchScope(reqApplyScope);
        setAllowMismatch(false);
      }
      if (err instanceof ApiError && err.status === 409 && err.code === 'worktree_isolation_required') {
        setUseWorktree(true);
        setError(t('handoffErrWorktreeRequired'));
      } else {
        setError(handoffErrorMessage(err, 'apply'));
      }
    } finally {
      end?.();
      inFlightRef.current = false;
      if (mountedRef.current) setApplying(false);
    }
  }

  const busy = preparing || applying;
  const patchInfo = prepared ? formatPatchSummary(prepared.handoff.patch_sha256, prepared.handoff.patch_bytes) : null;
  const canPrepare = !demo && !busy && hosts.length > 0 && Boolean(nextStep.trim());
  const canConfirm = !demo && !busy && !wsLoading && Boolean(nextStep.trim()) &&
    targetValid && hasValidWorkspace && (!mismatch || allowMismatch);
  const busyHint = applying ? t('handoffApplying') : preparing ? t('handoffPreparing') : undefined;
  const blockedHint = demo ? t('handoffErrForbidden') : busyHint || (!hosts.length ? t('handoffNoTargets') : undefined);
  const confirmHint = blockedHint || (wsLoading ? t('handoffLoadingWorkspaces') : !nextStep.trim() ? t('handoffNextRequired')
    : !targetValid || !hasValidWorkspace ? t('cmdHandoffWorkspace')
    : mismatch && !allowMismatch ? t('handoffErrRepoMismatch') : undefined);
  const remoteLabel = prepared?.handoff.repo_ref.remote
    ? prepared.handoff.repo_ref.remote.startsWith('redacted:')
      ? prepared.handoff.repo_ref.remote.slice(0, 21)
      : prepared.handoff.repo_ref.remote
    : '';

  return <Modal title={t('handoffTitle')} close={close} busy={applying}>
    <form class="stack cmd-handoff-form" onSubmit={event => { event.preventDefault(); void runApply(); }}>
      {demo && <Notice error>{t('handoffErrForbidden')}</Notice>}
      {!demo && !hosts.length && <Notice>{t('handoffNoTargets')}</Notice>}
      {hosts.length > 0 && <>
        <div class="cmd-handoff-grid">
          <label class="field">
            <span>{t('handoffTargetNode')}</span>
            <select value={targetNodeId} disabled={applying} onChange={e => {
              const nextId = e.currentTarget.value;
              const nextNode = hosts.find(h => h.id === nextId);
              const nextAdapter = initialAdapter(nextNode);
              pickedAdapter.current = false;
              setTargetNodeId(nextId);
              setTargetAdapterId(nextAdapter);
              setTargetWorkspaceId('');
              setWsState({ scope: '', rows: [], ready: false });
              setWsLoading(Boolean(nextId && nextAdapter && !demo));
              setMismatchScope('');
              setAllowMismatch(false);
              setError('');
            }}>
              {hosts.map(host => <option key={host.id} value={host.id}>{host.name}</option>)}
            </select>
          </label>
          <label class="field">
            <span>{t('handoffTargetAdapter')}</span>
            <select value={targetAdapterId} disabled={applying || !selectedNode?.adapters.length} onChange={e => {
              const nextAdapter = e.currentTarget.value;
              pickedAdapter.current = true;
              setTargetAdapterId(nextAdapter);
              setTargetWorkspaceId('');
              setWsState({ scope: '', rows: [], ready: false });
              setWsLoading(Boolean(targetNodeId && nextAdapter && !demo));
              setMismatchScope('');
              setAllowMismatch(false);
              setError('');
            }}>
              {(selectedNode?.adapters ?? []).map(adapter =>
                <option key={adapter.id} value={adapter.id}>{agentDisplay(adapter.id, adapter.display_name)}</option>)}
            </select>
          </label>
        </div>
        <label class="field">
          <span>{t('handoffTargetWorkspace')}</span>
          <select value={targetWorkspaceId} disabled={applying || wsLoading || !workspaces.length} onChange={e => {
            setTargetWorkspaceId(e.currentTarget.value);
            setMismatchScope('');
            setAllowMismatch(false);
            setError('');
          }}>
            {wsLoading && <option value="">{t('handoffLoadingWorkspaces')}</option>}
            {!wsLoading && !workspaces.length && <option value="">{t('handoffNoWorkspaces')}</option>}
            {workspaces.map(ws => <option key={ws.id} value={ws.id}>{ws.name}</option>)}
          </select>
        </label>
        {wsError && <Notice error>{wsError}</Notice>}
        <div class="row wrap cmd-handoff-flags">
          <label class="row"><input type="checkbox" checked={effectiveUseWorktree} disabled={applying || !canReuseWorkspace}
            onChange={e => {
              if (!canReuseWorkspace) return;
              setUseWorktree(e.currentTarget.checked);
              setMismatchScope('');
              setAllowMismatch(false);
              setError('');
            }}/>{t('handoffUseWorktree')}</label>
          <label class="row"><input type="checkbox" checked={includePatch} disabled={busy}
            onChange={e => { setIncludePatch(e.currentTarget.checked); markEdited(); }}/>{t('handoffIncludePatch')}</label>
        </div>
        {!canReuseWorkspace && <small class="muted">{t('handoffWorktreeRequiredHint')}</small>}
        <label class="field">
          <span>{t('handoffDoneItems')}</span>
          <textarea rows={3} value={doneText} disabled={busy} style={{ overflowX: 'hidden', overflowWrap: 'anywhere' }} placeholder={t('handoffDonePlaceholder')}
            onInput={e => { setDoneText(e.currentTarget.value); markEdited(); }}/>
        </label>
        <label class="field">
          <span>{t('handoffNextStep')}</span>
          <textarea rows={2} required value={nextStep} disabled={busy} style={{ overflowX: 'hidden', overflowWrap: 'anywhere' }}
            placeholder={t('handoffNextPlaceholder')}
            onInput={e => { setNextStep(e.currentTarget.value); markEdited(); }}/>
        </label>
        <div class="cmd-handoff-grid">
          <label class="field">
            <span>{t('handoffOpenQuestions')}</span>
            <textarea rows={2} value={questionsText} disabled={busy} style={{ overflowX: 'hidden', overflowWrap: 'anywhere' }}
              onInput={e => { setQuestionsText(e.currentTarget.value); markEdited(); }}/>
          </label>
          <label class="field">
            <span>{t('handoffConstraints')}</span>
            <textarea rows={2} value={constraintsText} disabled={busy} style={{ overflowX: 'hidden', overflowWrap: 'anywhere' }}
              onInput={e => { setConstraintsText(e.currentTarget.value); markEdited(); }}/>
          </label>
        </div>
        {prepared && <div class="stack cmd-handoff-preview">
          <div class="row spread wrap">
            <strong>{t('handoffPreview')}</strong>
            <span class="badge">
              {t('handoffPatch')}: {patchInfo ? t('handoffPatchSummary', { hash: patchInfo.shortHash, size: patchInfo.sizeLabel }) : t('handoffNoPatch')}
            </span>
          </div>
          <div class="cmd-handoff-ref">
            <span class="muted">{t('handoffRepoRef')}:</span>{' '}
            <code>{prepared.handoff.repo_ref.branch} @ {prepared.handoff.repo_ref.base_commit.slice(0, 7)}</code>
            {remoteLabel && <> · <code class="cmd-handoff-remote">{remoteLabel}</code></>}
          </div>
          {prepared.warnings.length > 0 && <div class="cmd-warn-banner" role="status">
            <strong>{t('handoffWarnings')}</strong>
            <ul>{prepared.warnings.map((item, i) => <li key={i}>{item}</li>)}</ul>
          </div>}
        </div>}
        {stale && <Notice>{t('handoffStaleHint')}</Notice>}
        {mismatch && <div class="cmd-warn-banner" role="alert">
          <label class="row">
            <input type="checkbox" checked={allowMismatch} disabled={applying}
              onChange={e => setAllowMismatch(e.currentTarget.checked)}/>
            <span>{t('handoffAllowMismatch')}</span>
          </label>
        </div>}
      </>}
      {error && <Notice error>{error}</Notice>}
      <div class="row wrap spread">
        <button type="button" disabled={applying} title={applying ? busyHint : undefined} onClick={close}>{t('cancel')}</button>
        <div class="row wrap">
          <button type="button" disabled={!canPrepare}
            title={!canPrepare ? blockedHint || t('handoffNextRequired') : undefined}
            onClick={() => void runPrepare()}>
            {preparing ? t('handoffPreparing') : prepared ? t('handoffRePrepare') : t('handoffPrepare')}
          </button>
          <button type="submit" class="primary" disabled={!canConfirm} title={confirmHint}>
            {applying ? t('handoffApplying') : t('handoffConfirm')}
          </button>
        </div>
      </div>
    </form>
  </Modal>;
}
