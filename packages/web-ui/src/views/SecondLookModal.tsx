import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import { requestSecondLook, type ReadOnlyMode, type SecondLookResponse } from '../commanderOpsApi';
import { t, type Key } from '../i18n';
import { eligibleHostNodes, sliceCodePoints } from '../splitHelpers';
import { beginWrite, getState, useStore } from '../state';
import { agentDisplay, type MeshAdapter } from '../types';
import { Modal, Notice } from '../ui';

export const SECOND_LOOK_MAX_FOCUS = 1000;

export interface SecondLookSource {
  initialFocus?: string;
  nodeId: string;
  adapterId: string;
  threadId: string;
  title?: string;
}

export interface SecondLookErrorInfo {
  kind: 'target' | 'sensitive' | 'other';
  reason?: string;
  warnings?: string[];
  key?: Key;
}

type AdapterLike = Pick<MeshAdapter, 'id' | 'capabilities' | 'policy_support'> & {
  read_only_mode?: unknown;
  skip_permissions?: unknown;
};

export function classifyAdapterReadOnly(adapter?: AdapterLike, local = true): ReadOnlyMode | 'unsupported' {
  if (adapter?.policy_support?.read_only === 'unsupported') return 'unsupported';
  if (!local || !adapter || adapter.skip_permissions === true) return 'prompt_only';
  const caps = adapter.capabilities;
  if (adapter.id === 'agy-acp' && caps?.approvals === false) return 'prompt_only';
  if (adapter.policy_support) return adapter.policy_support.read_only ?? 'prompt_only';
  if (adapter.read_only_mode === 'enforced' || caps?.read_only_enforced === true) return 'enforced';
  return 'prompt_only';
}

export function secondLookTargetReasonKey(reason?: string): Key {
  if (reason === 'target_changed') return 'secondLookConfirmChanged';
  if (reason === 'cross_node_and_skip_permissions') return 'secondLookConfirmBoth';
  if (reason === 'skip_permissions') return 'secondLookConfirmSkipPerm';
  return 'secondLookConfirmCrossNode';
}

export function secondLookErrorInfo(err: unknown): SecondLookErrorInfo {
  if (err instanceof ApiError) {
    const data = err.data as { reason?: unknown; warnings?: unknown } | undefined;
    if (err.status === 409 && err.code === 'target_confirmation_required') {
      return { kind: 'target', reason: typeof data?.reason === 'string' ? data.reason : undefined };
    }
    if (err.status === 409 && err.code === 'sensitive_confirmation_required') {
      const warnings = Array.isArray(data?.warnings)
        ? data.warnings.filter((item): item is string => typeof item === 'string')
        : [];
      return { kind: 'sensitive', warnings };
    }
    if (err.code === 'unsupported_policy') return { kind: 'other', key: 'policyUnsupported' };
    if (err.status === 403) return { kind: 'other', key: 'secondLookErrForbidden' };
    if (err.status === 413) return { kind: 'other', key: 'secondLookErrTooLarge' };
    if (err.status === 404) return { kind: 'other', key: 'secondLookErrNotFound' };
    if (err.status === 409 && err.code === 'thread_busy') return { kind: 'other', key: 'secondLookErrBusy' };
    if (err.status === 409 && err.code === 'turn_rejected') return { kind: 'other', key: 'secondLookErrTurnRejected' };
  }
  return { kind: 'other' };
}

function defaultAdapterFor(adapters: readonly { id: string; online?: boolean }[], preferDifferent?: string): string {
  if (preferDifferent) {
    const otherOnline = adapters.find(a => a.id !== preferDifferent && a.online !== false);
    if (otherOnline) return otherOnline.id;
    const other = adapters.find(a => a.id !== preferDifferent);
    if (other) return other.id;
  }
  return adapters.find(a => a.online !== false)?.id ?? adapters[0]?.id ?? '';
}

export default function SecondLookModal({ source, epoch, canSplit, close, onOpenReview }: {
  source: SecondLookSource;
  epoch: number;
  canSplit: boolean;
  close: () => void;
  onOpenReview: (result: SecondLookResponse, mode: 'jump' | 'split') => void;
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
  const [focus, setFocus] = useState(() => sliceCodePoints(source.initialFocus ?? '', SECOND_LOOK_MAX_FOCUS));
  const [includeDiff, setIncludeDiff] = useState(true);
  const [confirmTarget, setConfirmTarget] = useState(false);
  const [targetPrompt, setTargetPrompt] = useState<{ scope: string; reason?: string }>();
  const [confirmSensitive, setConfirmSensitive] = useState(false);
  const [sensitivePrompt, setSensitivePrompt] = useState<{ scope: string; warnings: string[] }>();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState<SecondLookResponse>();

  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController>();
  const mountedRef = useRef(true);
  const epochRef = useRef(epoch);
  epochRef.current = epoch;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (result) return;
    if (!selectedNode) {
      if (targetNodeId) setTargetNodeId('');
      if (targetAdapterId) setTargetAdapterId('');
      return;
    }
    if (selectedNode.id !== targetNodeId) {
      setTargetNodeId(selectedNode.id);
      setConfirmTarget(false);
      setTargetPrompt(undefined);
      setConfirmSensitive(false);
      setSensitivePrompt(undefined);
    }
    if (!selectedNode.adapters.some(a => a.id === targetAdapterId)) {
      setTargetAdapterId(defaultAdapterFor(selectedNode.adapters, selectedNode.id === source.nodeId ? source.adapterId : undefined));
      setConfirmTarget(false);
      setTargetPrompt(undefined);
      setConfirmSensitive(false);
      setSensitivePrompt(undefined);
    }
  }, [result, selectedNode, targetNodeId, targetAdapterId, source.nodeId, source.adapterId]);

  const selectedAdapter = selectedNode?.adapters.find(a => a.id === targetAdapterId);
  const readOnlyMode = classifyAdapterReadOnly(selectedAdapter, selectedNode?.id === selfId);
  const targetValid = Boolean(selectedNode && selectedAdapter && readOnlyMode !== 'unsupported');
  const targetScope = JSON.stringify([targetNodeId, targetAdapterId]);
  const diffScope = JSON.stringify([targetNodeId, targetAdapterId, includeDiff]);
  const isCrossNode = Boolean(targetNodeId && targetNodeId !== source.nodeId);
  const isAgySkip = Boolean(
    selectedAdapter?.id === 'agy-acp' && (selectedNode?.id !== selfId || selectedAdapter.capabilities?.approvals === false),
  );
  const serverTargetReason = targetPrompt?.scope === targetScope ? targetPrompt.reason : undefined;
  const needsTargetConfirm = Boolean(targetValid && (isCrossNode || isAgySkip || targetPrompt?.scope === targetScope));
  const targetReason = serverTargetReason ?? (
    isCrossNode && isAgySkip ? 'cross_node_and_skip_permissions'
      : isCrossNode ? 'cross_node'
        : isAgySkip ? 'skip_permissions'
          : undefined
  );
  const sensitiveWarnings = sensitivePrompt?.scope === diffScope ? sensitivePrompt.warnings : undefined;
  const focusCount = [...focus].length;
  const canSubmit = !demo && !submitting && targetValid && !result
    && (!needsTargetConfirm || confirmTarget)
    && (!sensitiveWarnings || confirmSensitive);
  const submitHint = demo ? t('secondLookErrForbidden') : submitting ? t('secondLookStarting')
    : readOnlyMode === 'unsupported' ? t('policyUnsupported')
    : !targetValid ? t('secondLookNoTargets') : needsTargetConfirm && !confirmTarget ? t(secondLookTargetReasonKey(targetReason))
    : sensitiveWarnings && !confirmSensitive ? t('secondLookConfirmSensitive') : undefined;

  function resetTargetConfirmations() {
    setConfirmTarget(false);
    setTargetPrompt(undefined);
    setConfirmSensitive(false);
    setSensitivePrompt(undefined);
    setError('');
  }

  async function submit() {
    if (inFlightRef.current || !canSubmit) return;
    const reqEpoch = epoch;
    const reqNodeId = targetNodeId;
    const reqAdapterId = targetAdapterId;
    const reqIncludeDiff = includeDiff;
    const reqTargetScope = targetScope;
    const reqDiffScope = diffScope;
    const reqFocus = sliceCodePoints(focus.trim(), SECOND_LOOK_MAX_FOCUS);
    const reqConfirmTarget = needsTargetConfirm && confirmTarget;
    const reqConfirmSensitive = Boolean(sensitiveWarnings && confirmSensitive);
    const abort = abortRef.current = new AbortController();
    inFlightRef.current = true;
    setSubmitting(true);
    setError('');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(reqEpoch);
      const response = await requestSecondLook(
        { node: source.nodeId, adapter: source.adapterId },
        source.threadId,
        {
          target_node_id: reqNodeId !== source.nodeId ? reqNodeId : undefined,
          target_adapter_id: reqAdapterId,
          focus: reqFocus || undefined,
          include_diff: reqIncludeDiff,
          confirm_target: reqConfirmTarget,
          confirm_sensitive: reqConfirmSensitive,
        },
        abort.signal,
      );
      if (abort.signal.aborted || !mountedRef.current || epochRef.current !== reqEpoch || getState().epoch !== reqEpoch) return;
      setResult(response);
    } catch (err) {
      if (abort.signal.aborted || !mountedRef.current || epochRef.current !== reqEpoch || getState().epoch !== reqEpoch) return;
      const info = secondLookErrorInfo(err);
      if (info.kind === 'target') {
        setTargetPrompt({ scope: reqTargetScope, reason: info.reason });
        setConfirmTarget(false);
      } else if (info.kind === 'sensitive') {
        setSensitivePrompt({ scope: reqDiffScope, warnings: info.warnings ?? [] });
        setConfirmSensitive(false);
      } else {
        setError(info.key ? t(info.key) : errorText(err));
      }
    } finally {
      end?.();
      if (abortRef.current === abort) abortRef.current = undefined;
      inFlightRef.current = false;
      if (mountedRef.current) setSubmitting(false);
    }
  }

  function openReview(mode: 'jump' | 'split') {
    if (!result || !mountedRef.current || epochRef.current !== epoch || getState().epoch !== epoch) return;
    onOpenReview(result, mode);
  }

  const reviewNodeName = result ? (nodes.find(n => n.id === result.review_node_id)?.name ?? result.review_node_id) : '';
  const reviewAdapterName = result
    ? agentDisplay(
        result.review_adapter_id,
        nodes.find(n => n.id === result.review_node_id)?.adapters.find(a => a.id === result.review_adapter_id)?.display_name,
      )
    : '';

  return <Modal title={t('secondLookTitle')} close={close} busy={submitting}>
    {result ? <div class="stack">
      <div class="stack cmd-handoff-preview">
        <div class="row spread wrap">
          <strong>{t('secondLookCreated', { node: reviewNodeName, label: reviewAdapterName })}</strong>
          <span class={result.read_only_mode === 'enforced' ? 'badge' : 'badge warning'}>
            {t(result.read_only_mode === 'enforced' ? 'secondLookModeEnforced' : 'secondLookModePromptOnly')}
          </span>
        </div>
        <div class="cmd-handoff-ref"><code>{result.review_thread_id}</code></div>
        {result.read_only_mode === 'prompt_only' && <div class="cmd-warn-banner" role="status">
          <span>{t('secondLookModePromptOnlyHint')}</span>
        </div>}
        {result.truncated && <Notice>{t('secondLookTruncated')}</Notice>}
        {result.warnings.length > 0 && <div class="cmd-warn-banner" role="status">
          <strong>{t('handoffWarnings')}</strong>
          <ul>{result.warnings.map((item, i) => <li key={i}>{item}</li>)}</ul>
        </div>}
      </div>
      <div class="row wrap spread">
        <button type="button" onClick={close}>{t('close')}</button>
        <div class="row wrap">
          {canSplit && <button type="button" onClick={() => openReview('split')}>{t('secondLookOpenSplit')}</button>}
          <button type="button" class="primary" onClick={() => openReview('jump')}>{t('secondLookJump')}</button>
        </div>
      </div>
    </div> : <form class="stack cmd-handoff-form" onSubmit={event => { event.preventDefault(); void submit(); }}>
      <small class="muted">{t('secondLookSubtitle')}</small>
      {demo && <Notice error>{t('secondLookErrForbidden')}</Notice>}
      {!demo && !hosts.length && <Notice>{t('secondLookNoTargets')}</Notice>}
      {hosts.length > 0 && <>
        <div class="cmd-handoff-grid">
          <label class="field">
            <span>{t('handoffTargetNode')}</span>
            <select value={targetNodeId} disabled={submitting} onChange={e => {
              const nextId = e.currentTarget.value;
              const nextNode = hosts.find(h => h.id === nextId);
              setTargetNodeId(nextId);
              setTargetAdapterId(nextNode
                ? defaultAdapterFor(nextNode.adapters, nextNode.id === source.nodeId ? source.adapterId : undefined)
                : '');
              resetTargetConfirmations();
            }}>
              {hosts.map(host => <option key={host.id} value={host.id}>{host.name}</option>)}
            </select>
          </label>
          <label class="field">
            <span>{t('handoffTargetAdapter')}</span>
            <select value={targetAdapterId} disabled={submitting || !selectedNode?.adapters.length} onChange={e => {
              setTargetAdapterId(e.currentTarget.value);
              resetTargetConfirmations();
            }}>
              {(selectedNode?.adapters ?? []).map(adapter =>
                <option key={adapter.id} value={adapter.id} disabled={adapter.policy_support?.read_only === 'unsupported'}>
                  {agentDisplay(adapter.id, adapter.display_name)}</option>)}
            </select>
          </label>
        </div>
        {readOnlyMode === 'unsupported' ? null : readOnlyMode === 'enforced' ? <div class="row wrap">
          <span class="badge">{t('secondLookModeEnforced')}</span>
          <small class="muted">{t('secondLookModeEnforcedHint')}</small>
        </div> : <div class="cmd-warn-banner" role="status">
          <strong>{t('secondLookModePromptOnly')}</strong>
          <span>{t('secondLookModePromptOnlyHint')}</span>
        </div>}
        <label class="field">
          <span class="row spread">
            <span>{t('secondLookFocus')}</span>
            <small class="muted">{t('secondLookFocusCount', { count: focusCount, max: SECOND_LOOK_MAX_FOCUS })}</small>
          </span>
          <textarea rows={3} maxLength={SECOND_LOOK_MAX_FOCUS} value={focus} disabled={submitting} style={{ overflowX: 'hidden', overflowWrap: 'anywhere' }}
            placeholder={t('secondLookFocusPlaceholder')}
            onInput={e => {
              setFocus(sliceCodePoints(e.currentTarget.value, SECOND_LOOK_MAX_FOCUS));
              if (error) setError('');
            }}/>
        </label>
        <div class="row wrap cmd-handoff-flags">
          <label class="row">
            <input type="checkbox" checked={includeDiff} disabled={submitting} onChange={e => {
              setIncludeDiff(e.currentTarget.checked);
              setConfirmSensitive(false);
              setSensitivePrompt(undefined);
              setError('');
            }}/>
            <span>{t('secondLookIncludeDiff')}</span>
          </label>
        </div>
        {needsTargetConfirm && <div class="cmd-warn-banner" role="alert">
          <label class="row">
            <input type="checkbox" checked={confirmTarget} disabled={submitting}
              onChange={e => setConfirmTarget(e.currentTarget.checked)}/>
            <span>{t(secondLookTargetReasonKey(targetReason))}</span>
          </label>
        </div>}
        {sensitiveWarnings && <div class="cmd-warn-banner" role="alert">
          <strong>{t('handoffWarnings')}</strong>
          {sensitiveWarnings.length > 0 && <ul>{sensitiveWarnings.map((item, i) => <li key={i}>{item}</li>)}</ul>}
          <label class="row">
            <input type="checkbox" checked={confirmSensitive} disabled={submitting}
              onChange={e => setConfirmSensitive(e.currentTarget.checked)}/>
            <span>{t('secondLookConfirmSensitive')}</span>
          </label>
        </div>}
      </>}
      {error && <Notice error>{error}</Notice>}
      <div class="row wrap spread">
        <button type="button" disabled={submitting} title={submitting ? t('secondLookStarting') : undefined} onClick={close}>{t('cancel')}</button>
        <button type="submit" class="primary" disabled={!canSubmit} title={submitHint}>
          {submitting ? t('secondLookStarting') : t('secondLookStart')}
        </button>
      </div>
    </form>}
  </Modal>;
}
