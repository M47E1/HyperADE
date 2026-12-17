import { Fragment } from 'preact';
import type { ComponentChildren } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { t as tx, useScope } from '../i18n/commander';
import { ApiError, errorText } from '../api';
import { readGitDiff, readGitSummary } from '../commanderApi';
import { readGitPrStatus, writeGit } from '../commanderOpsApi';
import { LINE_PAGE, parseDiff, reviewMarkdown, splitDiff } from '../diffParser';
import type { DiffLine, LiveDiffScope, ReviewComment, ReviewScope } from '../diffParser';
import type { AgentTarget, GitDiffFile, GitDiffResponse, GitFileStatus, GitSummary } from '../types';
import { Modal, Notice } from '../ui';

export type DiffSession = {
  comments?: ReviewComment[];
  sending?: boolean;
  reviewError?: string;
  listeners?: Set<() => void>;
  unavailable?: 404 | 501 | 503;
  conflicts?: string[];
};
export type DiffPaneProps = {
  target: AgentTarget; workspaceId: string; workspaceName?: string; initialPath?: string;
  checkpointSeq?: number; loadCheckpoint?: (signal: AbortSignal) => Promise<GitDiffResponse>; revision?: number;
  thread?: string; managedBranch?: string; demo?: boolean; running?: boolean; blocked?: boolean; reviewBlocked?: boolean;
  session: DiffSession;
  runWrite: (operation: () => Promise<void>) => Promise<boolean>;
  insert: (message: string, drawer: boolean) => boolean;
  send: (message: string, onError: (message: string) => void) => Promise<boolean>;
  onUndo?: (seq: number) => void;
};

type Confirm = { kind: 'discard'; path: string } | { kind: 'push'; branch: string } | { kind: 'pr' };
type Editor = { row: ReviewComment; text: string };
const remote = 'origin';
const scopeKeys = { all: 'diff.filterAll', staged: 'diff.filterStaged', unstaged: 'diff.filterUnstaged', checkpoint: 'diff.scopeCheckpoint' } as const;
const scopeLabel = (scope: ReviewScope) => tx(scopeKeys[scope]);
const isUntracked = (file: GitFileStatus) => file.index_status === '?' && file.worktree_status === '?';
const fileKey = (path: string, untracked = false) => JSON.stringify([path, untracked]);
const isStaged = (file?: GitFileStatus) => Boolean(file?.index_status.trim() && !/^[?!]$/.test(file.index_status));
const isUnstaged = (file?: GitFileStatus) => Boolean(file?.worktree_status.trim() && file.worktree_status !== '!');
const inScope = (file: GitFileStatus, scope: LiveDiffScope) =>
  scope === 'all' || (scope === 'staged' ? isStaged(file) : isUnstaged(file));

function prLink(value: string) {
  if (!/^https:\/\//i.test(value)) return undefined;
  try {
    const url = new URL(value);
    if (url.protocol === 'https:' && !url.username && !url.password) return url.href;
  } catch { /* Do not render an untrusted URL. */ }
}

function DiffFile({ file, split, edit, active, editor, children }: {
  file: GitDiffFile; split: boolean; edit: (path: string, line: DiffLine, side: ReviewComment['side']) => void;
  active?: ReviewComment; editor?: ComponentChildren; children?: ComponentChildren;
}) {
  const parsed = useMemo(() => parseDiff(file.diff ?? ''), [file.diff]);
  const [limit, setLimit] = useState(LINE_PAGE);
  const isSplit = split && !parsed.guarded;
  const pairs = useMemo(() => isSplit ? splitDiff(parsed.lines) : [], [parsed, isSplit]);
  const lines = parsed.guarded ? parsed.lines.slice(0, limit) : parsed.lines;
  const remaining = parsed.lines.length - lines.length;
  const matches = (line?: DiffLine) => active && (active.side === 'old' ? line?.oldLine : line?.newLine) === active.line;
  const number = (line: DiffLine, side: ReviewComment['side']) => {
    const n = side === 'old' ? line.oldLine : line.newLine;
    return n == null ? <span/> : <button type="button" class="diff-number"
      aria-label={tx(side === 'old' ? 'diff.commentOldLine' : 'diff.commentNewLine', { line: n })}
      onClick={() => edit(side === 'old' ? file.orig_path ?? file.path : file.path, line, side)}>{n}</button>;
  };
  const cell = (line: DiffLine | undefined, side: ReviewComment['side']) => line
    ? <div class="diff-cell" data-kind={line.type}>{number(line, side)}<code>{line.text}</code></div> : <div/>;
  return <section class="diff-card stack">
    <div class="row spread wrap">
      <strong class="diff-path">{file.path}</strong>
      <div class="row wrap">
        {(file.diff || file.additions > 0 || file.deletions > 0) && <>
          <span class="badge good">+{file.additions}</span>
          <span class="badge danger">-{file.deletions}</span>
        </>}
        {file.redacted && <span class="badge warning">{tx('diff.badgeRedacted')}</span>}
        {file.binary && <span class="badge">{tx('diff.badgeBinary')}</span>}
        {file.truncated && <span class="badge warning">{tx('diff.badgeTruncated')}</span>}
        {parsed.guarded && <span class="badge warning">{tx('diff.largeFile')}</span>}
      </div>
    </div>
    {children}
    {active && !lines.some(matches) && editor}
    {isSplit ? <div class="diff-code">
      {pairs.map((row, i) => row.meta ? <div class="diff-meta" key={i}>{row.meta.text}</div>
        : <Fragment key={i}>
          <div class="diff-split-row">{cell(row.old, 'old')}{cell(row.new, 'new')}</div>
          {matches(active?.side === 'old' ? row.old : row.new) && editor}
        </Fragment>)}
    </div> : lines.length > 0 && <div class="diff-code">
      {lines.map((line, i) => line.type === 'meta' ? <div class="diff-meta" key={i}>{line.text}</div>
        : <Fragment key={i}>
          <div class="diff-unified-row" data-kind={line.type}>{number(line, 'old')}{number(line, 'new')}
            <code>{line.type === 'add' ? '+' : line.type === 'del' ? '-' : ' '}{line.text}</code>
          </div>
          {matches(line) && editor}
        </Fragment>)}
    </div>}
    {remaining > 0 && <div class="row spread wrap">
      <small>{tx('diff.linesShown', { shown: lines.length, total: parsed.lines.length })}</small>
      <button type="button" onClick={() => setLimit(n => n + LINE_PAGE)}>
        {tx('diff.loadMoreLines', { count: Math.min(remaining, LINE_PAGE) })}
      </button>
    </div>}
  </section>;
}

export default function DiffPane({
  target, workspaceId, initialPath, checkpointSeq, loadCheckpoint, revision, thread, managedBranch,
  demo, running, blocked, reviewBlocked, session, runWrite, insert, send, onUndo, drawer,
}: DiffPaneProps & { drawer: boolean }) {
  useScope();
  const historical = checkpointSeq != null || Boolean(loadCheckpoint);
  const [scope, setScope] = useState<LiveDiffScope>('all');
  const reviewScope = historical ? 'checkpoint' : scope;
  const [includeUntracked, setIncludeUntracked] = useState(Boolean(initialPath));
  const [selectedPath, setSelectedPath] = useState(initialPath ?? '');
  const [summary, setSummary] = useState<GitSummary>();
  const [diff, setDiff] = useState<GitDiffResponse>();
  const [split, setSplit] = useState(false);
  const [reading, setReading] = useState(false);
  const [readError, setReadError] = useState('');
  const [tick, setTick] = useState(0);
  const [, redrawSession] = useState(0);
  useEffect(() => {
    const listeners = session.listeners ??= new Set();
    const refresh = () => redrawSession(n => n + 1);
    listeners.add(refresh);
    refresh(); // Reconcile results that arrived between render and subscription.
    return () => { listeners.delete(refresh); };
  }, [session]);
  const comments = session.comments ?? [];
  const mixedScopes = new Set(comments.map(row => row.scope)).size > 1;
  const commentLabel = (row: ReviewComment) => tx(mixedScopes || row.scope !== reviewScope ? 'diff.commentAtScope' : 'diff.commentAt',
    { path: row.path, line: row.line, scope: scopeLabel(row.scope) });
  const [editor, setEditor] = useState<Editor>();
  const editorInput = useRef<HTMLTextAreaElement>(null);
  useEffect(() => { editorInput.current?.focus(); }, [editor?.row.id, split]);
  const [direct, setDirect] = useState(false);
  const [message, setMessage] = useState('');
  const [confirm, setConfirm] = useState<Confirm>();
  const [writing, setWriting] = useState(false);
  const writingLock = useRef(false);
  const { unavailable, conflicts } = session;
  const [threadBusy, setThreadBusy] = useState(false);
  const [remoteDenied, setRemoteDenied] = useState(false);
  const [notice, setNotice] = useState('');
  const [writeError, setWriteError] = useState('');
  const [undo, setUndo] = useState<number>();
  const [prStatus, setPrStatus] = useState<'checking' | 'ready' | 'missing' | 'failed' | 'local-only'>('checking');
  const [prRefresh, setPrRefresh] = useState(0);
  const [pr, setPr] = useState<{ href: string; number?: number }>();
  const managed = !historical && Boolean(managedBranch && summary?.branch === managedBranch);
  const disabled = Boolean(demo || running || blocked || unavailable || threadBusy || writing || reading || readError || !summary?.is_git_repo);
  const directDisabled = Boolean(demo || running || blocked || reviewBlocked || threadBusy || historical);

  useEffect(() => {
    const abort = new AbortController();
    setReading(true); setReadError(''); setDiff(undefined); setEditor(undefined);
    const load = loadCheckpoint ? loadCheckpoint(abort.signal).then(patch => [undefined, patch] as const) : Promise.all([
      readGitSummary(target, workspaceId, abort.signal),
      readGitDiff(target, { workspace_id: workspaceId, scope, path: selectedPath || undefined, include_untracked: includeUntracked }, abort.signal),
    ]);
    void load.then(([sum, patch]) => {
      if (!abort.signal.aborted) { setSummary(sum); setDiff(patch); }
    }).catch(error => {
      if (!abort.signal.aborted) { setSummary(undefined); setReadError(errorText(error)); }
    }).finally(() => {
      if (!abort.signal.aborted) setReading(false);
    });
    return () => abort.abort();
  }, [target.node, target.adapter, workspaceId, scope, historical ? '' : selectedPath, includeUntracked, tick, loadCheckpoint, revision]);

  useEffect(() => { if (!running) setThreadBusy(false); }, [running]);

  function failure(error: unknown, operation: 'local' | 'merge' | 'push' | 'pr') {
    if (error instanceof ApiError) {
      if (error.status === 404 || error.status === 501 || error.status === 503) {
        if (operation === 'local' || operation === 'merge') {
          session.unavailable = error.status; notifySession(); return;
        }
        if (operation === 'pr') { setPrStatus('failed'); return; }
      }
      if (error.status === 403 && error.code === 'git_remote_local_only') { setRemoteDenied(true); return; }
      if (error.status === 409) {
        switch (error.code) {
          case 'thread_busy': setThreadBusy(true); return;
          case 'nothing_to_commit': setWriteError(tx('diff.nothingToCommit')); return;
          case 'dirty_worktree': setWriteError(tx('diff.dirtyWorktree')); return;
          case 'merge_conflict': {
            if (operation !== 'merge') break;
            const paths = (error.cause as { conflicts?: unknown } | undefined)?.conflicts;
            const names = Array.isArray(paths) ? paths.filter((path): path is string => typeof path === 'string') : [];
            session.conflicts = names; notifySession(); setTick(n => n + 1);
            return;
          }
        }
      }
    }
    setWriteError(errorText(error));
  }

  useEffect(() => {
    if (!managed || demo || unavailable || remoteDenied) return;
    const abort = new AbortController();
    setPrStatus('checking');
    void readGitPrStatus(target, workspaceId, abort.signal).then(status => {
      if (!abort.signal.aborted) setPrStatus(status.available && status.authenticated ? 'ready' : 'missing');
    }).catch(error => {
      if (!abort.signal.aborted) setPrStatus(error instanceof ApiError && error.status === 403 &&
        error.code === 'git_remote_local_only' ? 'local-only' : 'failed');
    });
    return () => abort.abort();
  }, [managed, demo, unavailable, remoteDenied, target.node, target.adapter, workspaceId, prRefresh]);

  async function mutate(operation: () => Promise<void>, kind: 'local' | 'merge' | 'push' | 'pr' = 'local') {
    if (historical || disabled || writingLock.current || session.unavailable) return;
    writingLock.current = true; setWriting(true);
    setWriteError(''); setNotice('');
    try {
      await runWrite(async () => {
        try {
          await operation();
          setTick(n => n + 1);
        } catch (error) { failure(error, kind); }
      });
    } finally { writingLock.current = false; setWriting(false); }
  }

  function saveComments(rows: ReviewComment[]) {
    session.comments = rows;
    notifySession();
  }

  function notifySession() {
    session.listeners?.forEach(notify => notify());
  }

  function startComment(path: string, row: DiffLine, side: ReviewComment['side']) {
    const line = side === 'old' ? row.oldLine : row.newLine;
    if (line == null) return;
    const id = JSON.stringify([reviewScope, path, line, side]);
    const item = comments.find(c => c.id === id) ?? { id, scope: reviewScope, path, line, side, snippet: row.text, comment: '' };
    setEditor({ row: item, text: item.comment });
  }

  async function sendComments() {
    const submitted = session.comments;
    if (session.sending || !submitted?.length || (direct && directDisabled)) return;
    const markdown = reviewMarkdown(submitted, tx('diff.reviewHeading'), scopeLabel);
    session.sending = true; session.reviewError = ''; notifySession();
    try {
      const sent = direct ? await send(markdown, error => { session.reviewError = error; notifySession(); }) : insert(markdown, drawer);
      if (sent) session.comments = (session.comments ?? []).filter(comment => !submitted.includes(comment));
    } finally { session.sending = false; notifySession(); }
  }

  const counts = summary?.counts;
  const statuses = useMemo(() => new Map(summary?.files?.map(file => [fileKey(file.path, isUntracked(file)), file])), [summary?.files]);
  const files = useMemo(() => {
    if (!diff?.files) return undefined;
    const matchesPath = (file: Pick<GitDiffFile, 'path' | 'orig_path'>) => !selectedPath ||
      file.path === selectedPath || file.orig_path === selectedPath;
    if (historical) return diff.files.filter(matchesPath);
    const visible = diff.files.filter(file => !file.untracked || scope !== 'staged');
    const listed = new Set(visible.map(file => fileKey(file.path, file.untracked)));
    // The all-scope patch can be empty when staged and unstaged edits cancel
    // out. Keep file actions available from the status record in that case.
    const fromStatus = (summary?.files ?? []).filter(file => !listed.has(fileKey(file.path, isUntracked(file))) && matchesPath(file) &&
      (!isUntracked(file) || includeUntracked) && inScope(file, scope));
    return [...visible, ...fromStatus.map(file => ({
      path: file.path, orig_path: file.orig_path, redacted: file.redacted, untracked: isUntracked(file),
      diff: '', additions: 0, deletions: 0, binary: false, truncated: false,
    }))];
  }, [diff, historical, includeUntracked, scope, selectedPath, summary?.files]);
  const editorFile = editor?.row.scope === reviewScope && files?.find(file =>
    (editor.row.side === 'old' ? file.orig_path ?? file.path : file.path) === editor.row.path &&
      (!file.untracked || editor.row.side === 'new'));
  const editorForm = editor && <form class="diff-card stack" onSubmit={event => {
    event.preventDefault();
    if (!editor.text.trim()) return;
    const updated = { ...editor.row, comment: editor.text.trim() };
    const rows = session.comments ?? [];
    saveComments(rows.some(c => c.id === updated.id) ? rows.map(c => c.id === updated.id ? updated : c) : [...rows, updated]);
    setEditor(undefined);
  }}>
    <label class="field"><span>{commentLabel(editor.row)}</span>
      <textarea ref={editorInput} rows={2} value={editor.text} onInput={event => setEditor({ ...editor, text: event.currentTarget.value })}/>
    </label>
    <div class="row wrap">
      <button type="submit" disabled={!editor.text.trim()}>{tx('diff.saveComment')}</button>
      {editor.row.comment && <button type="button" onClick={() => {
        saveComments((session.comments ?? []).filter(c => c.id !== editor.row.id)); setEditor(undefined);
      }}>{tx('diff.deleteComment')}</button>}
      <button type="button" onClick={() => setEditor(undefined)}>{tx('cmd.cancel')}</button>
    </div>
  </form>;
  const conflictPaths = conflicts?.length ? conflicts : summary?.files?.filter(file => /U/.test(file.index_status + file.worktree_status)
    || /^(AA|DD)$/.test(file.index_status + file.worktree_status)).map(file => file.path) ?? [];
  return <div class="diff-pane stack">
    <div class="row wrap">
      {summary?.branch && <span class="badge good">{summary.branch}</span>}
      {summary?.head && <span class="badge">{summary.head.slice(0, 7)}</span>}
      {counts && <>
        <span class="badge">{tx('diff.badgeStaged', { count: counts.staged })}</span>
        <span class="badge">{tx('diff.badgeUnstaged', { count: counts.unstaged })}</span>
        <span class="badge">{tx('diff.badgeUntracked', { count: counts.untracked })}</span>
        {counts.conflicted > 0 && <span class="badge danger">{tx('diff.badgeConflicted', { count: counts.conflicted })}</span>}
      </>}
      <button type="button" disabled={reading || writing} onClick={() => {
        if (!running) setThreadBusy(false);
        if (session.unavailable === 503) {
          session.unavailable = undefined;
          notifySession();
        }
        setPrRefresh(n => n + 1);
        setTick(n => n + 1);
      }}>{tx(reading ? 'diff.loading' : 'diff.refresh')}</button>
    </div>
    <div class="row wrap">
      {!historical && <>
        {(['all', 'staged', 'unstaged'] as const).map(id => <button key={id} type="button" aria-pressed={scope === id}
          onClick={() => setScope(id)}>{scopeLabel(id)}</button>)}
        <label class="row"><input type="checkbox" checked={includeUntracked}
          onChange={event => setIncludeUntracked(event.currentTarget.checked)}/>{tx('diff.includeUntracked')}</label>
      </>}
      {selectedPath && <button type="button" onClick={() => setSelectedPath('')}>{tx('diff.viewAllFiles')}</button>}
      <button type="button" aria-pressed={!split} onClick={() => setSplit(false)}>{tx('diff.unified')}</button>
      <button type="button" aria-pressed={split} onClick={() => setSplit(true)}>{tx('diff.split')}</button>
    </div>
    {readError && <Notice error>{readError}</Notice>}
    {summary?.git_available === false && <Notice error>{tx('diff.errNoGit')}</Notice>}
    {summary?.git_available && !summary.is_git_repo && <Notice>{tx('diff.notGitRepo')}</Notice>}
    {(summary?.truncated || diff?.truncated) && <Notice>{tx('diff.listTruncated')}</Notice>}
    {!historical && <>
      {demo ? <Notice>{tx('diff.demoReadOnly')}</Notice> : unavailable
        ? <Notice>{tx(unavailable === 503 ? 'diff.writeTemporarilyUnavailable' : 'diff.writeUnavailable')}</Notice>
        : (running || threadBusy) && <Notice>{tx('diff.threadBusy')}</Notice>}
      {remoteDenied && <Notice>{tx('diff.localOnly')}</Notice>}
      {writeError && <Notice error>{writeError}</Notice>}
      {notice && <Notice>{notice}</Notice>}
      {undo != null && <div class="row wrap diff-card" role="status">
        <span>{tx('diff.undoDiscard', { seq: undo })}</span>
        {onUndo && <button type="button" disabled={disabled} onClick={() => onUndo(undo)}>{tx('checkpoint.undo')}</button>}
      </div>}
    </>}
    {conflicts && !historical && <section class="diff-card stack" role="status">
      <strong>{tx('diff.mergeConflict')}</strong>
      {conflictPaths.length > 0 && <ul>{conflictPaths.map(path => <li key={path}><code>{path}</code></li>)}</ul>}
      <div class="row wrap">
        <button type="button" disabled={disabled} onClick={() => void mutate(async () => {
          await writeGit(target, workspaceId, 'merge/abort', {});
          session.conflicts = undefined; notifySession(); setNotice(tx('diff.mergeAborted'));
        })}>{tx('diff.abortMerge')}</button>
        <button type="button" onClick={() => insert(tx('diff.conflictPrompt') +
          (conflictPaths.length ? '\n' + conflictPaths.map(path => '- ' + JSON.stringify(path)).join('\n') : ''), drawer)}>
          {tx('diff.sendConflicts')}
        </button>
      </div>
    </section>}
    {summary?.files?.length ? <div class="row wrap">
      {summary.files.filter(file => inScope(file, scope)).map(file => <button key={fileKey(file.path, isUntracked(file))} type="button" aria-pressed={selectedPath === file.path}
        onClick={() => {
          if (file.index_status === '?') setIncludeUntracked(true);
          setSelectedPath(prev => prev === file.path ? '' : file.path);
        }}>
        <code>{file.index_status}{file.worktree_status}</code> {file.path}{file.redacted ? tx('diff.redactedSuffix') : ''}
      </button>)}
    </div> : null}
    {comments.length > 0 && <section class="diff-card stack">
      <div class="row wrap">
        <button type="button" disabled={session.sending || (direct && directDisabled)}
          onClick={() => void sendComments()}>{tx('diff.sendComments', { count: comments.length })}</button>
        <select aria-label={tx('diff.sendMethod')} value={direct ? 'direct' : 'insert'}
          onChange={event => setDirect(event.currentTarget.value === 'direct')}>
          <option value="insert">{tx('diff.insertInput')}</option>
          <option value="direct" disabled={directDisabled}>{tx('diff.sendDirect')}</option>
        </select>
      </div>
      <div class="row wrap">{comments.map(row => <button type="button" key={row.id}
        onClick={() => setEditor({ row, text: row.comment })}>{commentLabel(row)}</button>)}</div>
      {reviewBlocked && !historical && <small>{tx('diff.directRestricted')}</small>}
      {session.reviewError && <Notice error>{session.reviewError}</Notice>}
      {editor && !editorFile && editorForm}
    </section>}
    {files && (files.length ? files.map(file => {
      const key = fileKey(file.path, file.untracked);
      const status = statuses.get(key);
      const staged = isStaged(status);
      const unstaged = isUnstaged(status);
      const paths = status?.orig_path && status.index_status === 'R' ? [file.path, status.orig_path] : [file.path];
      return <Fragment key={key}>
        <DiffFile file={file} split={split} edit={startComment} active={file === editorFile ? editor?.row : undefined} editor={editorForm}>
          {!historical && <div class="row wrap">
            <button type="button" disabled={disabled || file.redacted || !unstaged}
              onClick={() => void mutate(async () => {
                const result = await writeGit(target, workspaceId, 'stage', { paths: [file.path] });
                if (!result?.staged) setWriteError(tx('diff.noWriteReceipt'));
              })}>{tx('diff.stage')}</button>
            <button type="button" disabled={disabled || file.redacted || !staged}
              onClick={() => void mutate(async () => { await writeGit(target, workspaceId, 'unstage', { paths }); })}>{tx('diff.unstage')}</button>
            <button type="button" disabled={disabled || file.redacted || !unstaged}
              onClick={() => setConfirm({ kind: 'discard', path: file.path })}>{tx('diff.discard')}</button>
          </div>}
        </DiffFile>
      </Fragment>;
    }) : <p class="empty">{tx('diff.empty')}</p>)}
    {!historical && <section class="diff-card stack">
      <form class="stack" onSubmit={event => {
        event.preventDefault();
        const value = message.trim();
        if (!value) return;
        void mutate(async () => {
          const result = await writeGit(target, workspaceId, 'commit', { message: value });
          setMessage(''); session.conflicts = undefined; notifySession();
          setNotice(tx('diff.committed', { commit: result.commit.slice(0, 7) }));
        });
      }}>
        <label class="field"><span>{tx('diff.commitMessage')}</span>
          <textarea rows={2} value={message} disabled={disabled} onInput={event => setMessage(event.currentTarget.value)}/>
        </label>
        <div class="row wrap">
          <button type="button" disabled={demo || !summary?.is_git_repo}
            onClick={() => insert(tx('diff.commitPrompt'), drawer)}>{tx('diff.draftCommit')}</button>
          <button type="submit" disabled={disabled || !message.trim()}>{tx('diff.commit')}</button>
        </div>
      </form>
      {managed && <>
        <div class="row wrap">
          <button type="button" disabled={disabled || Boolean(conflicts)} onClick={() => void mutate(async () => {
            await writeGit(target, workspaceId, 'merge', {}); setNotice(tx('diff.merged'));
          }, 'merge')}>{tx('diff.merge')}</button>
          <button type="button" disabled={disabled || remoteDenied || !managedBranch}
            onClick={() => { if (managedBranch) setConfirm({ kind: 'push', branch: managedBranch }); }}>{tx('diff.push')}</button>
          <button type="button" disabled={disabled || remoteDenied || prStatus !== 'ready'}
            onClick={() => setConfirm({ kind: 'pr' })}>{tx('diff.createPr')}</button>
        </div>
        {!demo && !unavailable && !remoteDenied && prStatus !== 'ready' && <small role="status">
          {tx(prStatus === 'checking' ? 'diff.prChecking' : prStatus === 'missing' ? 'diff.prRequiresGh'
            : prStatus === 'local-only' ? 'diff.prLocalOnly' : 'diff.prProbeFailed')}
        </small>}
        {pr && <a href={pr.href} target="_blank" rel="noopener noreferrer">{pr.number == null
          ? tx('diff.prLink') : tx('diff.prLinkNumber', { number: pr.number })}</a>}
      </>}
    </section>}
    {confirm && <Modal title={tx(confirm.kind === 'discard' ? 'diff.discard' : confirm.kind === 'push' ? 'diff.push' : 'diff.createPr')}
      close={() => setConfirm(undefined)}>
      <form class="stack" onSubmit={event => {
        event.preventDefault();
        if (disabled || (confirm.kind !== 'discard' && (!managed || remoteDenied)) ||
          (confirm.kind === 'push' && confirm.branch !== managedBranch)) return;
        const values = new FormData(event.currentTarget);
        const title = String(values.get('title') ?? '').trim();
        if (confirm.kind === 'pr' && (!title || prStatus !== 'ready')) return;
        setConfirm(undefined);
        void mutate(async () => {
          if (confirm.kind === 'discard') {
            const receipt = await writeGit(target, workspaceId, 'discard', { paths: [confirm.path], thread_id: thread || undefined });
            if (receipt?.discarded) {
              setUndo(Number.isSafeInteger(receipt.pre_discard_seq) ? receipt.pre_discard_seq ?? undefined : undefined);
              setNotice(tx('diff.discarded'));
            } else setWriteError(tx('diff.noWriteReceipt'));
          } else if (confirm.kind === 'push') {
            const result = await writeGit(target, workspaceId, 'push', { remote });
            if (result?.pushed) setNotice(tx('diff.pushed', { remote: result.remote, branch: result.branch }));
            else setWriteError(tx('diff.noWriteReceipt'));
          } else {
            const result = await writeGit(target, workspaceId, 'pr', {
              title, body: String(values.get('body') ?? ''), base: String(values.get('base') ?? '').trim() || undefined,
              draft: values.has('draft'),
            });
            const href = prLink(result.url);
            setPr(href ? { href, number: result.number } : undefined);
            if (!href) setNotice(tx('diff.prLinkUnsafe'));
          }
        }, confirm.kind === 'discard' ? 'local' : confirm.kind);
      }}>
        {confirm.kind === 'discard' ? <p>{tx('diff.confirmDiscard', { path: confirm.path })}</p>
          : confirm.kind === 'push' ? <p>{tx('diff.confirmPush', { remote, branch: confirm.branch })}</p> : <>
            <label class="field"><span>{tx('diff.prTitle')}</span><input name="title" required/></label>
            <label class="field"><span>{tx('diff.prBody')}</span><textarea name="body" rows={4}/></label>
            <label class="field"><span>{tx('diff.prBase')}</span><input name="base"/></label>
            <label class="row"><input type="checkbox" name="draft"/>{tx('diff.prDraft')}</label>
          </>}
        <div class="row wrap">
          <button type="button" onClick={() => setConfirm(undefined)}>{tx('cmd.cancel')}</button>
          <button type="submit" disabled={disabled || (confirm.kind !== 'discard' && (!managed || remoteDenied))}>
            {tx(confirm.kind === 'discard' ? 'diff.discard' : confirm.kind === 'push' ? 'diff.push' : 'diff.createPr')}
          </button>
        </div>
      </form>
    </Modal>}
  </div>;
}
