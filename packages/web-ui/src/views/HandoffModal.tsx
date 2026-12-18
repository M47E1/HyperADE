import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import {
  applyHandoff, eligibleHostNodes, formatPatchSummary, HANDOFF_MAX_NEXT_CHARS,
  handoffErrorMessage, parseHandoffLines, prepareHandoff,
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
  const hosts = useMemo(() => (demo ? [] : eligibleHostNodes(nodes, selfId)), [nodes, selfId, demo]);

  const initialNode = useMemo(() => hosts.find(h => h.id === source.nodeId) ?? hosts[0], [hosts, source.nodeId]);
  const [targetNodeId, setTargetNodeId] = useState(() => initialNode?.id ?? '');
  const selectedNode = useMemo(() => hosts.find(h => h.id === targetNodeId) ?? hosts[0], [hosts, targetNodeId]);
  const [targetAdapterId, setTargetAdapterId] = useState(() =>
    selectedNode ? defaultAdapterFor(selectedNode.adapters, selectedNode.id === source.nodeId ? source.adapterId : undefined) : '',
  );
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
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
  const [mismatch, setMismatch] = useState(false);
  const [allowMismatch, setAllowMismatch] = useState(false);
  const prepareAbort = useRef<AbortController>();
  const didAutoPrepare = useRef(false);

  // Keep target selection valid if the mesh updates while the modal is open.
  useEffect(() => {
    if (!selectedNode) {
      if (targetNodeId) setTargetNodeId('');
      if (targetAdapterId) setTargetAdapterId('');
      return;
    }
    if (selectedNode.id !== targetNodeId) setTargetNodeId(selectedNode.id);
    if (!selectedNode.adapters.some(a => a.id === targetAdapterId)) {
      setTargetAdapterId(defaultAdapterFor(selectedNode.adapters, selectedNode.id === source.nodeId ? source.adapterId : undefined));
    }
  }, [selectedNode, targetNodeId, targetAdapterId, source.nodeId, source.adapterId]);

  useEffect(() => {
    setMismatch(false);
    setAllowMismatch(false);
    if (!targetNodeId || !targetAdapterId || demo) {
      setWorkspaces([]);
      setTargetWorkspaceId('');
      setWsError('');
      return;
    }
    const abort = new AbortController();
    setWsLoading(true);
    setWsError('');
    void readWorkspaces({ node: targetNodeId, adapter: targetAdapterId }, abort.signal)
      .then(rows => {
        if (abort.signal.aborted) return;
        setWorkspaces(rows);
        const preferred =
          (targetNodeId === source.nodeId && source.workspaceId && rows.find(w => w.id === source.workspaceId)) ||
          (source.workspaceName && rows.find(w => w.name === source.workspaceName)) ||
          rows[0];
        setTargetWorkspaceId(preferred?.id ?? '');
      })
      .catch(err => {
        if (abort.signal.aborted) return;
        setWorkspaces([]);
        setTargetWorkspaceId('');
        setWsError(errorText(err));
      })
      .finally(() => { if (!abort.signal.aborted) setWsLoading(false); });
    return () => abort.abort();
  }, [targetNodeId, targetAdapterId, demo, source.nodeId, source.workspaceId, source.workspaceName]);

  useEffect(() => () => { prepareAbort.current?.abort(); }, []);

  async function runPrepare(nextIncludePatch = includePatch) {
    if (demo) { setError(t('handoffErrForbidden')); return; }
    const step = nextStep.trim().slice(0, HANDOFF_MAX_NEXT_CHARS);
    if (!step) { setError(t('handoffNextRequired')); return; }
    prepareAbort.current?.abort();
    const abort = prepareAbort.current = new AbortController();
    setPreparing(true);
    setError('');
    setMismatch(false);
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
      if (abort.signal.aborted || getState().epoch !== epoch) return;
      setPrepared(result);
      setStale(false);
      // Reflect backend-redacted values in the editable inputs so the user inspects what will be sent.
      setDoneText(result.handoff.done_items.join('\n'));
      setNextStep(result.handoff.next_step);
      setQuestionsText(result.handoff.open_questions.join('\n'));
      setConstraintsText(result.handoff.constraints.join('\n'));
    } catch (err) {
      if (!abort.signal.aborted) setError(handoffErrorMessage(err));
    } finally {
      if (prepareAbort.current === abort) setPreparing(false);
    }
  }

  useEffect(() => {
    if (didAutoPrepare.current || demo || !hosts.length || !nextStep.trim()) return;
    didAutoPrepare.current = true;
    void runPrepare();
  }, [demo, hosts.length]);

  function markEdited() {
    if (prepared) setStale(true);
    setMismatch(false);
    setAllowMismatch(false);
  }

  async function runApply() {
    if (!prepared || stale || applying || preparing || demo) return;
    if (!targetNodeId || !targetAdapterId || !targetWorkspaceId) return;
    if (mismatch && !allowMismatch) return;
    setApplying(true);
    setError('');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      const result = await applyHandoff({
        target_node_id: targetNodeId,
        adapter_id: targetAdapterId,
        workspace_id: targetWorkspaceId,
        handoff: prepared.handoff,
        patch: prepared.patch,
        use_worktree: useWorktree,
        allow_base_mismatch: mismatch ? allowMismatch : undefined,
      });
      if (getState().epoch !== epoch) return;
      onComplete({
        paneId: source.paneId,
        nodeId: targetNodeId,
        adapterId: targetAdapterId,
        workspaceId: result.workspace_id,
        threadId: result.thread_id,
        warnings: Array.isArray(result.warnings) ? result.warnings : [],
      });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409 && err.code === 'repo_ref_mismatch') {
        setMismatch(true);
        setAllowMismatch(false);
      }
      setError(handoffErrorMessage(err));
    } finally {
      end?.();
      setApplying(false);
    }
  }

  const busy = preparing || applying;
  const patchInfo = prepared ? formatPatchSummary(prepared.handoff.patch_sha256, prepared.handoff.patch_bytes) : null;
  const canPrepare = !demo && !busy && hosts.length > 0 && Boolean(nextStep.trim());
  const canConfirm = !demo && !busy && Boolean(prepared) && !stale &&
    Boolean(targetNodeId && targetAdapterId && targetWorkspaceId) && (!mismatch || allowMismatch);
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
              setTargetNodeId(nextId);
              const nextNode = hosts.find(h => h.id === nextId);
              if (nextNode) {
                setTargetAdapterId(defaultAdapterFor(nextNode.adapters, nextNode.id === source.nodeId ? source.adapterId : undefined));
              }
              setError('');
            }}>
              {hosts.map(host => <option key={host.id} value={host.id}>{host.name}</option>)}
            </select>
          </label>
          <label class="field">
            <span>{t('handoffTargetAdapter')}</span>
            <select value={targetAdapterId} disabled={applying || !selectedNode?.adapters.length} onChange={e => {
              setTargetAdapterId(e.currentTarget.value);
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
            setMismatch(false);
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
          <label class="row"><input type="checkbox" checked={useWorktree} disabled={applying}
            onChange={e => setUseWorktree(e.currentTarget.checked)}/>{t('handoffUseWorktree')}</label>
          <label class="row"><input type="checkbox" checked={includePatch} disabled={busy}
            onChange={e => { setIncludePatch(e.currentTarget.checked); markEdited(); }}/>{t('handoffIncludePatch')}</label>
        </div>
        <label class="field">
          <span>{t('handoffDoneItems')}</span>
          <textarea rows={3} value={doneText} disabled={busy} placeholder={t('handoffDonePlaceholder')}
            onInput={e => { setDoneText(e.currentTarget.value); markEdited(); }}/>
        </label>
        <label class="field">
          <span>{t('handoffNextStep')}</span>
          <textarea rows={2} required maxLength={HANDOFF_MAX_NEXT_CHARS} value={nextStep} disabled={busy}
            placeholder={t('handoffNextPlaceholder')}
            onInput={e => { setNextStep(e.currentTarget.value); markEdited(); }}/>
        </label>
        <div class="cmd-handoff-grid">
          <label class="field">
            <span>{t('handoffOpenQuestions')}</span>
            <textarea rows={2} value={questionsText} disabled={busy}
              onInput={e => { setQuestionsText(e.currentTarget.value); markEdited(); }}/>
          </label>
          <label class="field">
            <span>{t('handoffConstraints')}</span>
            <textarea rows={2} value={constraintsText} disabled={busy}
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
        <button type="button" disabled={applying} onClick={close}>{t('cancel')}</button>
        <div class="row wrap">
          <button type="button" class={!prepared || stale ? 'primary' : undefined} disabled={!canPrepare}
            onClick={() => void runPrepare()}>
            {preparing ? t('handoffPreparing') : prepared ? t('handoffRePrepare') : t('handoffPrepare')}
          </button>
          <button type="submit" class={prepared && !stale ? 'primary' : undefined} disabled={!canConfirm}>
            {applying ? t('handoffApplying') : t('handoffConfirm')}
          </button>
        </div>
      </div>
    </form>
  </Modal>;
}
