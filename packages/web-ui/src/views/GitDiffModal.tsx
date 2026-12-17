import { useEffect, useState } from 'preact/hooks';
import { errorText, readGitDiff, readGitSummary } from '../api';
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

export default function GitDiffModal({ target, workspaceId, workspaceName, close }: {
  target: AgentTarget; workspaceId: string; workspaceName?: string; close: () => void;
}) {
  const [scope, setScope] = useState<'all' | 'staged' | 'unstaged'>('all');
  const [includeUntracked, setIncludeUntracked] = useState(false);
  const [selectedPath, setSelectedPath] = useState('');
  const [summary, setSummary] = useState<GitSummary>();
  const [diff, setDiff] = useState<GitDiffResponse>();
  const [limits, setLimits] = useState<Record<string, number>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [tick, setTick] = useState(0);

  useEffect(() => {
    const abort = new AbortController();
    setBusy(true); setError(''); setDiff(undefined); setLimits({});
    void Promise.all([
      readGitSummary(target, workspaceId, abort.signal),
      readGitDiff(target, { workspace_id: workspaceId, scope, path: selectedPath || undefined, include_untracked: includeUntracked }, abort.signal),
    ]).then(([sum, patch]) => {
      if (!abort.signal.aborted) { setSummary(sum); setDiff(patch); }
    }).catch(err => {
      if (!abort.signal.aborted) setError(errorText(err));
    }).finally(() => {
      if (!abort.signal.aborted) setBusy(false);
    });
    return () => abort.abort();
  }, [target.node, target.adapter, workspaceId, scope, selectedPath, includeUntracked, tick]);

  const counts = summary?.counts;
  return <Modal title={`只读 Git Diff · ${summary?.workspace_name || workspaceName || workspaceId}`} close={close}>
    <div class="stack">
      <div class="row spread wrap">
        <div class="row wrap">
          {summary?.branch && <span class="badge good">{summary.branch}</span>}
          {summary?.head && <span class="badge">{summary.head.slice(0, 7)}</span>}
          {counts && <>
            <span class="badge">暂存 {counts.staged}</span>
            <span class="badge">未暂存 {counts.unstaged}</span>
            <span class="badge">未跟踪 {counts.untracked}</span>
            {counts.conflicted > 0 && <span class="badge danger">冲突 {counts.conflicted}</span>}
          </>}
        </div>
        <button type="button" disabled={busy} onClick={() => setTick(n => n + 1)}><RefreshCw size={13}/>{busy ? '读取中…' : '刷新'}</button>
      </div>
      <div class="row wrap">
        {([['all', '全部'], ['staged', '已暂存'], ['unstaged', '未暂存']] as const).map(([id, label]) =>
          <button key={id} type="button" aria-pressed={scope === id} class={scope === id ? 'primary' : undefined}
            onClick={() => setScope(id)}>{label}</button>)}
        <label class="row"><input type="checkbox" checked={includeUntracked}
          onChange={e => setIncludeUntracked(e.currentTarget.checked)}/>含未跟踪文件</label>
        {selectedPath && <button type="button" onClick={() => setSelectedPath('')}>查看全部文件</button>}
      </div>
      {error && <Notice error>{error}</Notice>}
      {summary && summary.git_available === false && <Notice error>当前节点未检测到 Git 可执行文件，请检查安装或 PATH。</Notice>}
      {summary && summary.git_available !== false && !summary.is_git_repo && <Notice>当前工作区不是 Git 仓库。</Notice>}
      {summary?.truncated && <Notice>仓库变更较多，文件列表已截断显示。</Notice>}
      {summary?.files && summary.files.length > 0 && <div class="row wrap">
        {summary.files.map(file => <button key={file.path} type="button"
          class={selectedPath === file.path ? 'primary' : undefined}
          onClick={() => setSelectedPath(prev => prev === file.path ? '' : file.path)}>
          <code>{file.index_status}{file.worktree_status}</code> {file.path}{file.redacted ? '（脱敏）' : ''}
        </button>)}
      </div>}
      {diff && (diff.files.length === 0 ? <p class="empty">当前筛选下没有可显示的变更。</p>
        : <div class="stack" style={{ maxHeight: '48vh', overflow: 'auto' }}>
          {diff.files.map(file => {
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
                  {file.redacted && <span class="badge warning">敏感已脱敏</span>}
                  {file.binary && <span class="badge">二进制</span>}
                  {file.truncated && <span class="badge warning">已截断</span>}
                </div>
              </div>
              {file.diff && <pre style={{ margin: 0, overflow: 'auto', font: '11.5px/1.45 var(--mono)', background: 'var(--bg)', padding: '8px' }}>
                {visible.map((line, i) => <div key={i} style={{ background: diffLineBg(line), padding: '0 4px' }}>{line || ' '}</div>)}
              </pre>}
              {remaining > 0 && <div class="row spread wrap">
                <small class="muted">已显示前 {visible.length} / {allLines.length} 行</small>
                <button type="button" onClick={() => setLimits(prev => ({ ...prev, [file.path]: shown + LINE_PAGE }))}>再加载 {Math.min(remaining, LINE_PAGE)} 行</button>
              </div>}
            </section>;
          })}
        </div>)}
    </div>
  </Modal>;
}
