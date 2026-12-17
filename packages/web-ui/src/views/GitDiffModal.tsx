import { t as tx, useScope } from '../i18n/commander';
import { useEffect, useState } from 'preact/hooks';
import { errorText } from '../api';
import { readGitDiff, readGitSummary } from '../commanderApi';
import { RefreshCw } from '../IconsExtra';
import type { AgentTarget, GitDiffResponse, GitSummary } from '../types';
import { Modal, Notice } from '../ui';

const diffLineBg = (line: string) => {
  if (line.startsWith('+') && !line.startsWith('+++')) return 'color-mix(in srgb,var(--mint-ink) 16%,transparent)';
  if (line.startsWith('-') && !line.startsWith('---')) return 'color-mix(in srgb,var(--bad,#ff8ab6) 16%,transparent)';
  if (line.startsWith('@@')) return 'color-mix(in srgb,var(--second) 16%,transparent)';
  return 'transparent';
};

const LINE_PAGE = 400;

export default function GitDiffModal({ target, workspaceId, workspaceName, close, initialPath, checkpointSeq, loadCheckpoint, revision }: {
  target: AgentTarget; workspaceId: string; workspaceName?: string; close: () => void;
  initialPath?: string; checkpointSeq?: number; loadCheckpoint?: (signal: AbortSignal) => Promise<GitDiffResponse>; revision?: number;
}) {
  useScope();
  const [scope, setScope] = useState<'all' | 'staged' | 'unstaged'>('all');
  const [includeUntracked, setIncludeUntracked] = useState(Boolean(initialPath));
  const [selectedPath, setSelectedPath] = useState(initialPath ?? '');
  const [summary, setSummary] = useState<GitSummary>();
  const [diff, setDiff] = useState<GitDiffResponse>();
  const [limits, setLimits] = useState<Record<string, number>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [tick, setTick] = useState(0);

  useEffect(() => {
    const abort = new AbortController();
    setBusy(true); setError(''); setDiff(undefined); setLimits({});
    void (loadCheckpoint ? loadCheckpoint(abort.signal).then(patch => [undefined, patch] as const) : Promise.all([
      readGitSummary(target, workspaceId, abort.signal),
      readGitDiff(target, { workspace_id: workspaceId, scope, path: selectedPath || undefined, include_untracked: includeUntracked }, abort.signal),
    ])).then(([sum, patch]) => {
      if (!abort.signal.aborted) { setSummary(sum); setDiff(patch); }
    }).catch(err => {
      if (!abort.signal.aborted) setError(errorText(err));
    }).finally(() => {
      if (!abort.signal.aborted) setBusy(false);
    });
    return () => abort.abort();
  }, [target.node, target.adapter, workspaceId, scope, loadCheckpoint ? '' : selectedPath, includeUntracked, tick, loadCheckpoint, revision]);

  const counts = summary?.counts;
  const files = diff?.files?.filter(file => !loadCheckpoint || !selectedPath || file.path === selectedPath || file.orig_path === selectedPath);
  return <Modal title={checkpointSeq == null ? tx('diff.modalTitle', { workspace: summary?.workspace_name || workspaceName || workspaceId })
    : tx('checkpoint.diffTitle', { seq: checkpointSeq })} close={close}>
    <div class="stack">
      <div class="row spread wrap">
        <div class="row wrap">
          {summary?.branch && <span class="badge good">{summary.branch}</span>}
          {summary?.head && <span class="badge">{summary.head.slice(0, 7)}</span>}
          {counts && <>
            <span class="badge">{tx('diff.badgeStaged', { count: counts.staged })}</span>
            <span class="badge">{tx('diff.badgeUnstaged', { count: counts.unstaged })}</span>
            <span class="badge">{tx('diff.badgeUntracked', { count: counts.untracked })}</span>
            {counts.conflicted > 0 && <span class="badge danger">{tx('diff.badgeConflicted', { count: counts.conflicted })}</span>}
          </>}
        </div>
        <button type="button" disabled={busy} onClick={() => setTick(n => n + 1)}><RefreshCw size={13}/>{busy ? tx('diff.loading') : tx('diff.refresh')}</button>
      </div>
      <div class="row wrap">
        {!loadCheckpoint && <>
        {([['all', tx('diff.filterAll')], ['staged', tx('diff.filterStaged')], ['unstaged', tx('diff.filterUnstaged')]] as const).map(([id, label]) =>
          <button key={id} type="button" aria-pressed={scope === id} class={scope === id ? 'primary' : undefined}
            onClick={() => setScope(id)}>{label}</button>)}
        <label class="row"><input type="checkbox" checked={includeUntracked}
          onChange={e => setIncludeUntracked(e.currentTarget.checked)}/>{tx('diff.includeUntracked')}</label>
        </>}
        {selectedPath && <button type="button" onClick={() => setSelectedPath('')}>{tx('diff.viewAllFiles')}</button>}
      </div>
      {error && <Notice error>{error}</Notice>}
      {summary && summary.git_available === false && <Notice error>{tx('diff.errNoGit')}</Notice>}
      {summary && summary.git_available !== false && !summary.is_git_repo && <Notice>{tx('diff.notGitRepo')}</Notice>}
      {summary?.truncated && <Notice>{tx('diff.listTruncated')}</Notice>}
      {summary?.files && summary.files.length > 0 && <div class="row wrap">
        {summary.files.map(file => <button key={file.path} type="button"
          class={selectedPath === file.path ? 'primary' : undefined}
          onClick={() => setSelectedPath(prev => prev === file.path ? '' : file.path)}>
          <code>{file.index_status}{file.worktree_status}</code> {file.path}{file.redacted ? tx('diff.redactedSuffix') : ''}
        </button>)}
      </div>}
      {files && (files.length === 0 ? <p class="empty">{tx('diff.empty')}</p>
        : <div class="stack" style={{ maxHeight: '48vh', overflow: 'auto' }}>
          {files.map(file => {
            const allLines = file.diff ? file.diff.split('\n') : [];
            const shown = limits[file.path] ?? LINE_PAGE;
            const visible = allLines.slice(0, shown);
            const remaining = allLines.length - visible.length;
            return <section key={file.path} class="panel stack" style={{ padding: '10px', gap: '6px' }}>
              <div class="row spread wrap">
                <strong style={{ fontFamily: 'var(--mono)', fontSize: '12px', overflowWrap: 'anywhere' }}>{file.path}</strong>
                <div class="row">
                  <span class="badge good">+{file.additions}</span>
                  <span class="badge danger">-{file.deletions}</span>
                  {file.redacted && <span class="badge warning">{tx('diff.badgeRedacted')}</span>}
                  {file.binary && <span class="badge">{tx('diff.badgeBinary')}</span>}
                  {file.truncated && <span class="badge warning">{tx('diff.badgeTruncated')}</span>}
                </div>
              </div>
              {file.diff && <pre style={{ margin: 0, overflow: 'auto', font: '11.5px/1.45 var(--mono)', background: 'var(--bg)', padding: '8px' }}>
                {visible.map((line, i) => <div key={i} style={{ background: diffLineBg(line), padding: '0 4px' }}>{line || ' '}</div>)}
              </pre>}
              {remaining > 0 && <div class="row spread wrap">
                <small class="muted">{tx('diff.linesShown', { shown: visible.length, total: allLines.length })}</small>
                <button type="button" onClick={() => setLimits(prev => ({ ...prev, [file.path]: shown + LINE_PAGE }))}>{tx('diff.loadMoreLines', { count: Math.min(remaining, LINE_PAGE) })}</button>
              </div>}
            </section>;
          })}
        </div>)}
    </div>
  </Modal>;
}
