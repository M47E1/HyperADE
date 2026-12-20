import { useEffect, useState } from 'preact/hooks';
import { WORKTREE_PORT_STRIDE } from '../../../protocol/ts';
import { errorText } from '../api';
import { pruneWorktrees, readWorktrees, worktreeEnvSnippet, worktreePort, type GitAction, type PruneResult, type WorktreeEntry } from '../commanderOpsApi';
import { t, type Key } from '../i18n';
import type { AgentTarget } from '../types';
import { Modal, Notice } from '../ui';
import './worktreeHygiene.css';

const reasons: Record<string, Key> = {
  dirty_worktree: 'treeDirtySkip', unmerged_branch: 'treeUnmerged', unreadable: 'treeUnreadable',
  branch_not_deleted: 'treeKept', git_failed: 'treeGitFailed', locked_worktree: 'treeLocked',
};

function TreeRow({ entry }: { entry: WorktreeEntry }) {
  const [copied, setCopied] = useState<boolean>();
  const port = worktreePort(entry);
  const snippet = worktreeEnvSnippet(entry);
  async function copy() {
    try { await navigator.clipboard.writeText(snippet); setCopied(true); }
    catch { setCopied(false); }
  }
  return <article class="stack">
    <div class="row wrap"><strong>{entry.branch}</strong><code>{entry.task_id ?? 'N/A'}</code></div>
    <div class="row wrap">
      {entry.slot_id != null && port != null && <span class="badge">{t('treeSlot', { slot: entry.slot_id })} · {port}–{port + WORKTREE_PORT_STRIDE - 1}</span>}
      <span class="badge">↑ {entry.ahead ?? 'N/A'}</span>
      <span class={(entry.behind ?? 0) > 0 ? 'badge warning' : 'badge'}>↓ {entry.behind ?? 'N/A'}</span>
      {entry.dirty == null ? <span class="badge">N/A</span> : entry.dirty
        ? <span class="badge warning">{t('treeDirty', { count: entry.dirty_count ?? 'N/A' })}</span>
        : <span class="badge good">{t('treeClean')}</span>}
      {entry.linked_dirs?.map(dir => <code class="badge" key={dir}>{dir}</code>)}
      {snippet && <button type="button" onClick={copy}>{t(copied ? 'copiedEnv' : 'copyEnv')}</button>}
    </div>
    {copied === false && <input readOnly value={snippet} aria-label={t('copyEnv')} onFocus={e => e.currentTarget.select()}/>}
  </article>;
}

export default function WorktreeHygieneDrawer({ target, workspaceId, activeTask, localSetup, demo, disabled, busy, run, close, onPruned }: {
  target: AgentTarget; workspaceId: string; activeTask?: string; localSetup: boolean; demo: boolean; close: () => void;
  onPruned: (removed: boolean, paths: string[]) => void;
  disabled: boolean; busy: boolean; run: GitAction;
}) {
  const [trees, setTrees] = useState<WorktreeEntry[]>([]);
  const managed = trees.filter(row => row.is_hyperade);
  // HEAD in a linked checkout can be the very branch we are trying to protect.
  const targetRef = trees[0]?.head;
  const [result, setResult] = useState<PruneResult>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [tick, setTick] = useState(0);
  const refresh = () => setTick(n => n + 1);
  useEffect(() => {
    const abort = new AbortController();
    setLoading(true); setError('');
    void readWorktrees(target, workspaceId, abort.signal).then(rows => {
      if (!abort.signal.aborted) setTrees(rows);
    }).catch(err => { if (!abort.signal.aborted) { setTrees([]); setError(errorText(err)); } })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [target, workspaceId, tick]);
  const locked = !localSetup || demo || disabled || busy || loading || !managed.length || !targetRef;
  function prune() {
    if (locked) return;
    return run(async () => {
      setError(''); setResult(undefined);
      const result = await pruneWorktrees(target, workspaceId, targetRef);
      const deleted = [...result.pruned, ...result.skipped.flatMap(row => 'ok' in row && row.ok ? [row] : [])];
      const removed = deleted.some(row => row.task_id === activeTask || row.path === workspaceId);
      if (!removed) { setResult(result); refresh(); }
      onPruned(removed, deleted.map(row => row.path));
    }, message => setError(message === 'worktree_in_use_by_room' ? t('treeRoomReserved') : message));
  }
  return <Modal title={t('treeHygiene')} close={close} busy={busy}>
    <div class="tree-hygiene stack">
      <div class="row wrap">
        <button type="button" disabled={busy || loading} onClick={refresh}>{t(loading ? 'readingData' : 'refresh')}</button>
        <button type="button" class="primary" disabled={locked} onClick={prune}>{t('treePrune')}</button>
      </div>
      {error && <Notice error>{error}</Notice>}
      {result && <div role="status">
        <strong>{result.target_ref}</strong>
        {result.pruned.map(row => <p key={row.task_id}>{t('treePruned')} · {row.branch}</p>)}
        {result.skipped.map(row => <p key={row.task_id}>{t('ok' in row && row.ok ? 'treePruned' : 'treeSkipped')} · {row.branch}
          {' · '}{Object.hasOwn(reasons, row.reason) ? t(reasons[row.reason]) : row.reason}</p>)}
      </div>}
      {!loading && !managed.length && !error && <Notice>{t('treeEmpty')}</Notice>}
      {managed.map(entry => <TreeRow key={entry.path} entry={entry}/>)}
    </div>
  </Modal>;
}
