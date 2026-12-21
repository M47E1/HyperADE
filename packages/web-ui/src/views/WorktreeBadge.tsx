import { useEffect, useMemo, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import { deleteWorktree, readWorktrees, worktreePort, type GitAction, type Worktree, type WorktreeEntry } from '../commanderOpsApi';
import { t, translationFailed } from '../i18n';
import { readGitSummary } from '../routeApi';
import type { AgentTarget } from '../types';
import { Modal, Notice } from '../ui';

const preference = 'hyperade:isolated-worktree';
export function useIsolation() {
  const [isolated, setIsolated] = useState(() => {
    try { return localStorage.getItem(preference) !== 'false'; }
    catch { return true; }
  });
  return [isolated, (enabled: boolean) => {
    setIsolated(enabled);
    try { localStorage.setItem(preference, String(enabled)); } catch { /* Session only. */ }
  }] as const;
}

type Repository = { id: string; git: boolean; unborn?: boolean; tree?: Worktree; primaryPath?: string; error?: string };

export function isolationHint(id: string, repo?: Repository) {
  if (!id) return t('chooseIsolationTarget');
  if (!repo) return t('checkingRepo');
  if (repo.error) return t('repoCheckFailed', { error: repo.error });
  return repo.unborn ? t('initialCommit') : '';
}

const isRaceTree = (tree: Worktree) => tree.task_id.startsWith('race-') || tree.branch.startsWith('hyperade/race-');

export function useRepository(target: AgentTarget, id: string, recovery: number, path?: string) {
  const scope = id ? JSON.stringify([target.node, target.adapter, id]) : '';
  const [repo, setRepo] = useState<{ scope: string; value: Repository; branch?: string; entries?: WorktreeEntry[] }>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    if (!id) { setRepo(current => (current ? undefined : current)); return; }
    const abort = new AbortController();
    const { signal } = abort;
    setRepo(undefined);
    let git = false;
    void readGitSummary(target, id, AbortSignal.any([signal, AbortSignal.timeout(10_000)])).then(async summary => {
      if (signal.aborted) return;
      if (!summary.git_available || typeof summary.is_git_repo !== 'boolean') throw new Error(t('gitUnavailable'));
      git = summary.is_git_repo;
      if (!git || summary.unborn || !summary.branch?.startsWith('hyperade/')) {
        setRepo({ scope, value: { id, git, unborn: summary.unborn } });
        return;
      }
      // A branch name alone does not prove this is a managed checkout; wait for worktrees before marking ready.
      const entries = await readWorktrees(target, id, AbortSignal.any([signal, AbortSignal.timeout(10_000)]));
      if (signal.aborted) return;
      setRepo({ scope, value: { id, git, unborn: summary.unborn }, branch: summary.branch, entries });
    }).catch(error => {
      if (!signal.aborted) setRepo({ scope, value: { id, git, error: errorText(error) } });
    });
    return () => abort.abort();
  }, [target.node, target.adapter, id, recovery, retry, scope]);
  const repository = useMemo<Repository | undefined>(() => {
    if (repo?.scope !== scope) return;
    const { entries, branch, value } = repo;
    if (!entries) return value;
    const tree = entries.find((row): row is typeof row & Worktree =>
      row.is_hyperade && !!row.task_id && row.branch === branch && (!path || row.path === path));
    return tree ? { id: value.id, git: value.git, tree, primaryPath: entries[0].path } : value;
  }, [repo, scope, path]);
  return [repository, () => setRetry(n => n + 1)] as const;
}

export function WorktreeBadge({ target, workspace, tree, disabled, busy, allowForce = true, run, removed }: {
  target: AgentTarget; workspace: string; tree: Worktree; disabled: boolean; busy: boolean; allowForce?: boolean; run: GitAction;
  removed: (notice: string) => void;
}) {
  const canForce = allowForce && !isRaceTree(tree);
  const [open, setOpen] = useState(false);
  const [dirty, setDirty] = useState<string[]>();
  const [dropBranch, setDropBranch] = useState(false);
  const [error, setError] = useState('');
  const close = () => { setOpen(false); setDirty(undefined); setDropBranch(false); setError(''); };
  const clean = () => {
    if (dirty && !canForce) return;
    return run(async () => {
      setError('');
      try {
        const result = await deleteWorktree(target, workspace, tree.task_id, Boolean(dirty && canForce), dropBranch);
        if (!result?.ok) throw new Error(t('worktreeAck'));
        close();
        const notices = [];
        if (dropBranch && !result.branch_deleted) notices.push(t('branchKept', { branch: tree.branch }));
        if (result.checkpoint_cleanup_pending) notices.push(t('cleanupPending'));
        removed(notices.join(' '));
      } catch (err) {
        if (err instanceof ApiError && err.status === 409 && err.code === 'dirty_worktree') {
          const paths = Array.isArray(err.data?.dirty_paths) ? err.data.dirty_paths : [];
          if (paths.length || !canForce) {
            setDirty(paths.slice(0, 50));
            return;
          }
        }
        throw err;
      }
    }, setError);
  };

  return <>
    <span class="cmd-tree">
      <code title={tree.branch}>{tree.branch}</code>
      {tree.slot_id != null && <span class="badge">#{tree.slot_id} · {worktreePort(tree)}</span>}
      <button type="button" disabled={disabled} onClick={() => setOpen(true)}>{t('cleanTree')}</button>
    </span>
    {open && <Modal title={t('cleanTreeTitle', { branch: tree.branch })} close={close} busy={busy}>
      <div class="stack cmd-tree-confirm">
        {dirty ? <>
          <p>{canForce ? t('dirtyTree') : t('raceDirtyBlocked')}</p>
          {dirty.length > 0 && <pre tabIndex={0}>{dirty.join('\n')}</pre>}
        </> : <p>{t('cleanTreeHint')}</p>}
        <label class="row"><input type="checkbox" checked={dropBranch} disabled={busy || !!dirty}
          onChange={e => setDropBranch(e.currentTarget.checked)}/>{t('deleteMerged')}</label>
        {error && <Notice error>{error}</Notice>}
        <div class="row wrap">
          <button type="button" disabled={busy} onClick={close}>{dirty && !canForce ? t('close') : t('cancel')}</button>
          {(!dirty || canForce) && <button type="button" key={dirty ? 'force' : 'clean'} disabled={disabled || translationFailed('commander')} onClick={clean}>
            {dirty ? t('forceTree') : t('cleanTree')}
          </button>}
        </div>
      </div>
    </Modal>}
  </>;
}
