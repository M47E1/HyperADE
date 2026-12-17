import { useRef, useState } from 'preact/hooks';
import { ApiError, errorText } from './api';
import { t } from './i18n/commander';
import { Modal, Notice } from './ui';
import type { Worktree } from './commanderOpsApi';
import type { AgentTarget } from './types';

export function WorktreeBadge({ target, workspaceId, row, disabled, busy, run, onRemoved }: {
  target: AgentTarget; workspaceId: string; row: Worktree; disabled: boolean; busy: boolean;
  run: (operation: () => Promise<void>) => void; onRemoved: (branchKept?: string) => void;
}) {
  const [confirm, setConfirm] = useState<{ paths?: string[]; baseline?: boolean }>();
  const [deleteBranch, setDeleteBranch] = useState(false);
  const [error, setError] = useState('');
  const inFlight = useRef(false);
  const task = row.task_id;
  const canDelete = Boolean(task && row.branch === `hyperade/${task}`);

  const remove = (force: boolean) => {
    if (!task || !canDelete || disabled || inFlight.current) return;
    run(async () => {
      inFlight.current = true;
      setError('');
      try {
        const api = await import('./commanderOpsApi');
        const requestedBranchDelete = force && deleteBranch;
        const receipt = await api.deleteWorktree(target, workspaceId, task, force, requestedBranchDelete);
        if (!receipt?.removed) throw new Error(t('worktree.invalidRemoval'));
        setConfirm(undefined);
        onRemoved(requestedBranchDelete && receipt.branch_deleted === false ? row.branch ?? undefined : undefined);
      } catch (err) {
        if (err instanceof ApiError && err.status === 409 &&
          (err.code === 'dirty_worktree' || err.code === 'worktree_baseline_unavailable')) {
          const paths = (err.cause as { dirty_paths?: unknown } | null)?.dirty_paths;
          setConfirm({ paths: Array.isArray(paths) ? paths.filter((item): item is string => typeof item === 'string').slice(0, 50) : [],
            baseline: err.code === 'worktree_baseline_unavailable' });
        } else {
          setError(err instanceof ApiError && err.status === 403 && err.code === 'worktree_force_local_only'
            ? t('worktree.localOnly') : t('worktree.removeError', { error: errorText(err) }));
        }
      } finally { inFlight.current = false; }
    });
  };

  return <div class="cmd-worktree row wrap">
    <code title={row.branch ?? undefined}>{row.branch}</code>
    <span class="badge" data-status={row.dirty ? 'error' : undefined}>{t(row.dirty == null ? 'worktree.unknown' : row.dirty ? 'worktree.dirty' : 'worktree.clean')}</span>
    <small>{t('worktree.divergence', { ahead: row.ahead ?? t('worktree.unknownValue'), behind: row.behind ?? t('worktree.unknownValue') })}</small>
    {canDelete && <button type="button" disabled={disabled} onClick={() => { setDeleteBranch(false); setError(''); setConfirm({}); }}>
      {t('worktree.remove')}
    </button>}
    {confirm && <Modal title={t(confirm.paths ? 'worktree.forceTitle' : 'worktree.removeTitle', { branch: row.branch ?? '' })}
      close={() => setConfirm(undefined)} busy={busy}>
      <div class="stack">
        <p>{t(!confirm.paths ? 'worktree.removeExplanation' : confirm.baseline ? 'worktree.baselineExplanation' : 'worktree.dirtyExplanation')}</p>
        {Boolean(confirm.paths?.length) && <ul class="cmd-dirty-paths">{confirm.paths?.map((path, index) => <li key={index}><code>{path}</code></li>)}</ul>}
        {confirm.paths && <label class="row"><input type="checkbox" disabled={disabled} checked={deleteBranch}
          onChange={e => setDeleteBranch(e.currentTarget.checked)}/>{t('worktree.alsoDeleteBranch')}</label>}
        {error && <Notice error>{error}</Notice>}
        <div class="row wrap">
          <button type="button" autoFocus disabled={busy} onClick={() => setConfirm(undefined)}>{t('cmd.cancel')}</button>
          <button type="button" disabled={disabled} onClick={() => remove(Boolean(confirm.paths))}>
            {t(confirm.paths ? 'worktree.forceRemove' : 'worktree.remove')}
          </button>
        </div>
      </div>
    </Modal>}
  </div>;
}
