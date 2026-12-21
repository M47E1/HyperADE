import { useEffect, useMemo, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import { parseVerifyArgv, readVerifyProfile, resetVerifyRounds, runVerify, saveVerifyProfile, verifyLocked,
  type VerifyProfile, type VerifyRunResponse } from '../commanderOpsApi';
import { t } from '../i18n';
import type { AgentTarget } from '../types';
import { Modal, Notice } from '../ui';

function verifyError(error: unknown) {
  switch (error instanceof ApiError && error.code) {
    case 'owner_loopback_required': return t('verifyOwnerOnly');
    case 'invalid_verify_cwd': return t('verifyInvalidCwd');
    case 'verify_profile_not_found': return t('verifyMissing');
    case 'verify_exec_failed': return t('verifyExecFailed');
    case 'verify_state_full': return t('verifyStateFull');
    case 'invalid_request': return t('verifyInvalid');
    default: return errorText(error);
  }
}

export default function VerifyModal({ target, workspaceId, threadId, roundIdx, circuitBroken, result, canSendRepair,
  onResult, onSyncState, onSendRepair, onReset, close }: {
  target: AgentTarget; workspaceId: string; threadId: string; roundIdx: number; circuitBroken: boolean; result?: VerifyRunResponse;
  onSyncState: (roundIdx: number, circuitBroken: boolean) => void;
  canSendRepair: boolean; onResult: (result?: VerifyRunResponse) => void;
  onSendRepair: (prompt: string, nextRound: number) => void; onReset: () => void; close: () => void;
}) {
  const [profile, setProfile] = useState<VerifyProfile | null>(null);
  const [raw, setRaw] = useState('');
  const [timeout, setTimeoutValue] = useState('120');
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const abort = useMemo(() => new AbortController(), [workspaceId, target.adapter, threadId]);
  const { signal } = abort;
  const argv = parseVerifyArgv(raw);
  const seconds = Number(timeout || 120);
  const valid = !!argv?.length && Number.isFinite(seconds) && seconds > 0 && seconds <= 600;
  const saved = !!profile && seconds === profile.timeout_s && JSON.stringify(argv) === JSON.stringify(profile.argv);
  const locked = verifyLocked(roundIdx, result, circuitBroken);

  function populate(next: VerifyProfile | null) {
    setProfile(next);
    setRaw(next ? JSON.stringify(next.argv) : '');
    setTimeoutValue(String(next?.timeout_s ?? 120));
  }

  async function perform(action: 'load' | 'clear' | 'run' | 'reset') {
    setBusy(true);
    setError('');
    try {
      if (action === 'reset') {
        if (threadId) {
          const ack = await resetVerifyRounds(target, workspaceId, threadId, signal);
          if (!ack?.ok || ack.round_idx !== 0 || ack.circuit_broken !== false) throw new Error(t('requestFailed'));
        }
        if (!signal.aborted) onReset();
      } else if (action === 'run') {
        if (!saved) {
          if (!valid) return;
          const response = await saveVerifyProfile(workspaceId, argv, seconds, signal);
          if (signal.aborted) return;
          populate(response.profile);
          if (!locked) onResult(undefined);
        } else if (result && !locked) {
          onResult(undefined);
        }
        const next = await runVerify(target, {
          workspace_id: workspaceId, thread_id: threadId || undefined, round_idx: roundIdx, max_rounds: 2,
        }, signal);
        if (!signal.aborted) onResult(next);
      } else if (action === 'load') {
        const scope = threadId ? { adapter_id: target.adapter, thread_id: threadId } : undefined;
        const { profile, round_idx, circuit_broken } = await readVerifyProfile(workspaceId, scope, signal);
        if (signal.aborted) return;
        populate(profile);
        if (round_idx != null && circuit_broken != null) onSyncState(round_idx, circuit_broken);
      } else {
        const response = await saveVerifyProfile(workspaceId, null, undefined, signal);
        if (!signal.aborted) {
          populate(response.profile);
          if (!locked) onResult(undefined);
        }
      }
    } catch (err) {
      if (!signal.aborted) setError(verifyError(err));
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  useEffect(() => {
    void perform('load');
    return () => abort.abort();
  }, [abort]);

  return <Modal title={t('verifyTitle')} close={close}>
    <div class="stack">
      <label class="field">{t('verifyCommand')}
        <input value={raw} disabled={busy} placeholder="pytest -q" onInput={e => setRaw(e.currentTarget.value)}/>
      </label>
      <label class="field">{t('verifyTimeout')}
        <input type="number" max="600" step="any" placeholder="120" disabled={busy}
          value={timeout} onInput={e => setTimeoutValue(e.currentTarget.value)}/>
      </label>
      {raw.trim() && !valid && <span role="alert">{t('verifyInvalid')}</span>}
      <div class="row wrap">
        <button type="button" class="primary" disabled={busy || !valid} onClick={() => valid && perform('run')}>{t('verifySaveAndRun')}</button>
        <button type="button" disabled={busy || !profile} onClick={() => perform('clear')}>{t('verifyClear')}</button>
        {busy && <span role="status">{t('verifyBusy')}</span>}
      </div>
      {error && <Notice error>{error}</Notice>}
      <div class="row wrap" role="status">
        {locked ? <span class="badge danger">{t('cmdVerifyHuman')}</span>
          : result?.next_step === 'verified_green' ? <span class="badge good">{t('cmdVerifyGreen')}</span>
          : result && <span class="badge warning">{t('verifyRound', { round: result.round_idx, max: result.max_rounds })}</span>}
        {result && <small>{t('verifyStats', { ms: result.duration_ms, code: result.exit_code ?? 'N/A' })}
          {result.timed_out && ' · ' + t('verifyTimedOut')}</small>}
      </div>
      {result && <pre class="cmd-verify-tail">{result.output_tail}</pre>}
      {!locked && result?.next_step === 'retry_turn' && result.repair_prompt &&
        <button type="button" class="primary" disabled={busy || !saved || !canSendRepair} onClick={() => {
          if (!busy && saved && canSendRepair && result.repair_prompt) onSendRepair(result.repair_prompt, result.round_idx + 1);
        }}>{t('verifyRepair')}</button>}
      {(locked || roundIdx > 0) && <button type="button" disabled={busy} onClick={() => perform('reset')}>{t('verifyReset')}</button>}
    </div>
  </Modal>;
}
