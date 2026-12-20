import { useEffect, useMemo, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import { parseVerifyArgv, readVerifyProfile, runVerify, saveVerifyProfile, verifyLocked,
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
    case 'invalid_request': return t('verifyInvalid');
    default: return errorText(error);
  }
}

export default function VerifyModal({ target, workspaceId, roundIdx, result, canSendRepair, onResult,
  onSendRepair, onReset, close }: {
  target: AgentTarget; workspaceId: string; roundIdx: number; result?: VerifyRunResponse;
  canSendRepair: boolean; onResult: (result?: VerifyRunResponse) => void;
  onSendRepair: (prompt: string, nextRound: number) => void; onReset: () => void; close: () => void;
}) {
  const [profile, setProfile] = useState<VerifyProfile | null>(null);
  const [raw, setRaw] = useState('');
  const [timeout, setTimeoutValue] = useState('120');
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const abort = useMemo(() => new AbortController(), [workspaceId]);
  const { signal } = abort;
  const argv = parseVerifyArgv(raw);
  const seconds = Number(timeout || 120);
  const valid = !!argv?.length && Number.isInteger(seconds) && seconds >= 1 && seconds <= 600;
  const saved = !!profile && seconds === profile.timeout_s && JSON.stringify(argv) === JSON.stringify(profile.argv);
  const locked = verifyLocked(roundIdx, result);

  function populate(next: VerifyProfile | null) {
    setProfile(next);
    setRaw(next ? JSON.stringify(next.argv) : '');
    setTimeoutValue(String(next?.timeout_s ?? 120));
  }

  async function perform(action: 'load' | 'save' | 'clear' | 'run') {
    setBusy(true);
    setError('');
    try {
      if (action === 'run') {
        if (result && !locked) onResult(undefined);
        const next = await runVerify(target, { workspace_id: workspaceId, round_idx: roundIdx, max_rounds: 2 }, signal);
        if (!signal.aborted) onResult(next);
      } else {
        const response = action === 'load' ? await readVerifyProfile(workspaceId, signal)
          : await saveVerifyProfile(workspaceId, action === 'clear' ? null : argv, action === 'clear' ? undefined : seconds, signal);
        if (!signal.aborted) {
          populate(response.profile);
          if (action !== 'load' && !locked) onResult(undefined);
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
        <input value={raw} disabled={busy} placeholder='["pytest", "-q"]' onInput={e => setRaw(e.currentTarget.value)}/>
      </label>
      <label class="field">{t('verifyTimeout')}
        <input type="number" min={1} max={600} placeholder="120" disabled={busy}
          value={timeout} onInput={e => setTimeoutValue(e.currentTarget.value)}/>
      </label>
      {raw.trim() && !valid && <span role="alert">{t('verifyInvalid')}</span>}
      <div class="row wrap">
        <button type="button" disabled={busy || !valid || saved} onClick={() => valid && perform('save')}>{t('verifySave')}</button>
        <button type="button" disabled={busy || !profile} onClick={() => perform('clear')}>{t('verifyClear')}</button>
        <button type="button" class="primary" disabled={busy || !saved} onClick={() => perform('run')}>{t('verifyRun')}</button>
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
      {(locked || roundIdx > 0) && <button type="button" disabled={busy} onClick={onReset}>{t('verifyReset')}</button>}
    </div>
  </Modal>;
}
