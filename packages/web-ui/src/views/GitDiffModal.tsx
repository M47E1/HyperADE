import type { ComponentChildren } from 'preact';
import { useCallback, useEffect, useMemo, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import type { GitAction, Patch, Worktree, readCheckpointDiff } from '../commanderOpsApi';
import { commentsMarkdown, lineLabel, loadDiffComments, saveDiffComments, type DiffComment } from '../diffParser';
import { gitActions, PUSH_REMOTE, type PrStatus } from '../gitActionsApi';
import { language, t, translationFailed } from '../i18n';
import { readGitDiff, readGitSummary } from '../routeApi';
import type { AgentTarget, GitFileStatus, GitSummary } from '../types';
import { Modal, Notice } from '../ui';
import DiffPane, { type CommentDraft } from './DiffPane';
import type { DiffRequest } from './MessageBlocks';
import './diff.css';

export type DiffSession = {
  comments?: DiffComment[]; drafts: Map<string, CommentDraft>; restricted?: boolean; pr?: string; message?: string;
};
// Git persists the merge itself. Keep only the workspace's discard receipt in memory.
const undoPoints = new Map<string, string>();
const changes = new EventTarget();
const workspaceKey = (target: AgentTarget, id: string) => JSON.stringify([target.node, target.adapter, id]);
const unmerged = (file: GitFileStatus) => ['DD', 'AU', 'UD', 'UA', 'DU', 'AA', 'UU'].includes(file.index_status + file.worktree_status);

type Props = {
  target: AgentTarget; workspaceId: string; workspaceName?: string; close: () => void;
  primaryId?: string; openPrimary?: (workspace: string, prompt: string) => Promise<boolean>;
  thread?: string; root?: string; request?: DiffRequest; readCheckpoint?: typeof readCheckpointDiff;
  tree?: Worktree; sessions?: Map<string, DiffSession>;
  demo?: boolean; isolating?: boolean; disabled?: boolean; busy?: boolean; revision?: number; run?: GitAction;
  stillValid?: () => boolean;
  onSecondLook?: (text: string) => void;
  fill?: (text: string) => boolean; send?: (text: string, delivered: () => void, report: (message: string) => void) => void;
};
type Confirm = { kind: 'discard'; path: string } | { kind: 'push' | 'pr'; branch: string }
  | { kind: 'merge'; branch: string; target: string };
const emptyComments: DiffComment[] = [];
const danger = { color: 'var(--bad)' };
const desktop = '(min-width: 1200px)';
const dockWidth = (n: number) => Math.max(360, Math.min(760, Math.round(n)));

function Frame({ title, close, busy, children }: {
  title: string; close: () => void; busy?: boolean; children: ComponentChildren;
}) {
  const media = useMemo(() => matchMedia(desktop), []);
  const [wide, setWide] = useState(media.matches);
  const [width, setWidth] = useState(dockWidth(innerWidth * .36));
  useEffect(() => {
    const resize = () => setWide(media.matches);
    media.addEventListener('change', resize);
    return () => media.removeEventListener('change', resize);
  }, [media]);
  if (!wide) return <Modal title={title} close={close} busy={busy}>{children}</Modal>;

  const resize = (n: number) => setWidth(dockWidth(n));
  return <aside class="diff-dock" style={{ width }} aria-label={title}>
    <div role="separator" class="diff-grip" tabIndex={0} aria-orientation="vertical" aria-label={t('diffResize')}
      aria-valuemin={360} aria-valuemax={760} aria-valuenow={width}
      onPointerDown={e => e.currentTarget.setPointerCapture(e.pointerId)}
      onPointerMove={e => {
        if (e.currentTarget.hasPointerCapture(e.pointerId))
          resize(e.currentTarget.parentElement!.getBoundingClientRect().right - e.clientX);
      }}
      onKeyDown={e => {
        if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
          e.preventDefault();
          resize(e.currentTarget.parentElement!.clientWidth + (e.key === 'ArrowLeft' ? 32 : -32));
        }
      }}/>
    <header class="row spread"><h2>{title}</h2>
      <button type="button" disabled={busy} title={busy ? t('cmdBusy') : undefined} onClick={close}>{t('diffCollapse')}</button>
    </header>
    {children}
  </aside>;
}

export function fileMatchesScope(file: GitFileStatus, scope: 'all' | 'staged' | 'unstaged', includeUntracked: boolean) {
  if (file.index_status === '?') return scope !== 'staged' && includeUntracked;
  return scope === 'all' || (scope === 'staged' ? file.index_status : file.worktree_status) !== ' ';
}

function FileActions({ file, disabled, hint, stage, unstage, discard }: {
  file: GitFileStatus; disabled: boolean; hint?: string; stage: () => void; unstage: () => void; discard: () => void;
}) {
  const x = file.index_status, y = file.worktree_status;
  const conflict = unmerged(file);
  const locked = disabled || file.redacted;
  const reason = file.redacted ? t('redacted') : hint;
  const conflictHint = reason || (conflict ? t('cmdDiffResolveFirst') : undefined);
  return <>
    <button type="button" disabled={locked || y === ' '} title={reason || (y === ' ' ? t('cmdDiffUnstaged') : undefined)} onClick={stage}>{t('diffStage')}</button>
    <button type="button" disabled={locked || x === ' ' || x === '?' || conflict}
      title={conflictHint || (x === ' ' || x === '?' ? t('cmdDiffStaged') : undefined)} onClick={unstage}>{t('diffUnstage')}</button>
    <button type="button" class="danger" style={danger} disabled={locked || y === ' ' || conflict}
      title={conflictHint || (y === ' ' ? t('cmdDiffUnstaged') : undefined)} onClick={discard}>{t('diffDiscard')}</button>
  </>;
}

export default function GitDiffModal({ target, workspaceId, workspaceName, primaryId, openPrimary, thread = '', root, request, readCheckpoint, tree,
  demo, isolating, disabled, busy, revision, run, stillValid, fill, send, onSecondLook, close, sessions }: Props) {
  const seq = request?.seq;
  const history = seq != null;
  const directory = root ?? workspaceId;
  const windows = /^(?:[a-z]:[\\/]|(?:\\\\|\/\/)[^\\/]+[\\/][^\\/]+)/i.test(directory);
  const prefix = (windows ? directory.replaceAll('\\', '/') : directory).replace(/\/$/, '') + '/';
  const name = windows ? request?.path?.replaceAll('\\', '/') : request?.path;
  const requestedPath = name?.startsWith(prefix) ? name.slice(prefix.length) : name;
  const [filePath, setPath] = useState(requestedPath);
  const [scope, setScope] = useState<'all' | 'staged' | 'unstaged'>('all');
  const [untracked, setUntracked] = useState(!!name);
  const [split, setSplit] = useState(false);
  const [tick, setTick] = useState(0);
  const [summary, setSummary] = useState<GitSummary>();
  const entries = filePath ? summary?.files?.filter(row => row.path === filePath || row.orig_path === filePath) ?? [] : [];
  const matches = (next: typeof scope, include: boolean) => entries.some(row => fileMatchesScope(row, next, include));
  // A partial summary cannot rule out a requested path. Keep opaque POSIX names literal.
  const excluded = !history && filePath && (entries.length ? !matches(scope, true)
    : summary?.files && summary.truncated === false && !filePath.includes('\\'));
  const path = excluded ? undefined : filePath;
  function changeScope(next: typeof scope) {
    if (scope !== next && entries.length && !matches(next, untracked)) setPath(undefined);
    setScope(next);
  }
  function toggleUntracked(checked: boolean) {
    if (!checked && entries.length && !matches(scope, false)) setPath(undefined);
    setUntracked(checked);
  }
  const [primary, setPrimary] = useState<GitSummary>();
  const [reported, setReported] = useState<string[]>();
  const [patch, setPatch] = useState<Patch & { requested?: string; path_separator?: '/' | '\\' }>();
  const [loading, setLoading] = useState(true);
  const [readError, setReadError] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [confirm, setConfirm] = useState<Confirm>();
  const [status, setStatus] = useState<PrStatus>();
  const api = useMemo(() => gitActions(target, workspaceId), [target, workspaceId]);
  const workspace = workspaceKey(target, workspaceId);
  const base = primaryId && workspaceKey(target, primaryId);
  const head = !history && !demo && summary?.head;
  const sessionKey = JSON.stringify([target.node, target.adapter, workspaceId, thread, head || seq]);
  const storageKey = head ? 'hyperade:review:' + sessionKey : '';
  const session = useMemo<DiffSession>(() => {
    const value: DiffSession = sessions?.get(sessionKey) ?? { drafts: new Map() };
    if (storageKey && !value.comments) value.comments = loadDiffComments(storageKey);
    sessions?.set(sessionKey, value);
    return value;
  }, [sessions, sessionKey, storageKey]);
  // A receipt can arrive after switching to a checkpoint and reopening this review.
  const [, redraw] = useState(0);
  useEffect(() => {
    const sync = () => redraw(n => n + 1);
    changes.addEventListener(sessionKey, sync);
    return () => changes.removeEventListener(sessionKey, sync);
  }, [sessionKey]);
  const update = useCallback((fields: Partial<DiffSession>) => {
    Object.assign(session, fields);
    changes.dispatchEvent(new Event(sessionKey));
  }, [session, sessionKey]);
  const change = useCallback((comments: DiffComment[]) => {
    if (storageKey) saveDiffComments(storageKey, comments);
    update({ comments });
  }, [update, storageKey]);
  const { comments = emptyComments, drafts, message = '', pr } = session;
  const undo = !history && !demo && undoPoints.get(workspace);
  const branch = tree?.branch.startsWith('hyperade/') && summary?.branch === tree.branch ? tree.branch : '';
  const reason = history ? t('diffHistory') : demo ? t('diffDemo') : session.restricted ? t('desktopGitOnly')
    : translationFailed('commander') || translationFailed('modals') ? t('translationRetry') : '';
  const locked = !!reason || !!disabled || !!busy || !run || !summary?.is_git_repo || loading || !!readError;
  const counts = summary?.counts;
  const targetBranch = primary?.branch ?? '';
  const mergeWorkspace = branch ? primary : summary;
  const source = reported ? branch : mergeWorkspace?.merging && mergeWorkspace.merge_source;
  const owned = source && (!branch || source === branch);
  const unresolved = !!reported || !!mergeWorkspace?.counts?.conflicted;
  const conflicts = reported ?? mergeWorkspace?.files?.filter(file => unmerged(file) && !file.redacted).map(file => file.path) ?? [];
  const title = history ? t('checkpointTitle', { seq }) : t('diffTitle', { workspace: summary?.workspace_name || workspaceName || workspaceId });
  const bytes = new TextEncoder().encode(message).length;
  const refresh = () => setTick(n => n + 1);

  useEffect(() => {
    if (history) return;
    changes.addEventListener(workspace, refresh);
    if (base) changes.addEventListener(base, refresh);
    return () => {
      changes.removeEventListener(workspace, refresh);
      if (base) changes.removeEventListener(base, refresh);
    };
  }, [workspace, base, history]);

  useEffect(() => {
    setPath(requestedPath);
    setScope('all');
    setUntracked(!!requestedPath);
  }, [request, requestedPath]);

  useEffect(() => {
    if (excluded) setPath(undefined);
  }, [excluded]);

  useEffect(() => {
    const abort = new AbortController();
    const { signal } = abort;
    setReadError('');
    setLoading(true);
    const read = history ? readCheckpoint!(target, thread, seq, signal) : Promise.all([
      readGitSummary(target, workspaceId, signal),
      readGitDiff(target, { workspace_id: workspaceId, scope, path, include_untracked: scope !== 'staged' && untracked }, signal),
      primaryId ? readGitSummary(target, primaryId, signal).catch(() => undefined) : undefined,
    ]).then(([sum, diff, main]) => {
      if (!signal.aborted) {
        setSummary(sum);
        setPrimary(main);
        if (main?.merging != null) setReported(undefined);
      }
      return { ...diff, requested: path };
    });
    void read.then(value => { if (!signal.aborted) setPatch(value); })
      .catch(err => { if (!signal.aborted) setReadError(errorText(err)); })
      .finally(() => { if (!signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [target, thread, workspaceId, primaryId, seq, readCheckpoint, scope, history ? undefined : path, untracked, tick, history ? 0 : revision]);

  useEffect(() => {
    if (!branch || reason || status) return;
    const abort = new AbortController();
    void api.status(abort.signal).then(value => {
      if (!abort.signal.aborted) setStatus(value);
    }).catch(err => {
      if (abort.signal.aborted) return;
      if (err instanceof ApiError && err.status === 403) update({ restricted: true });
      else setError(errorText(err));
    });
    return () => abort.abort();
  }, [api, branch, reason, status, tick, update]);

  const isStillValid = () => !stillValid || stillValid();

  function write(job: () => Promise<unknown>, success = '', changed = workspace) {
    if (locked || !run || !isStillValid()) return;
    run(async () => {
      if (!isStillValid()) return;
      setError(''); setNotice('');
      try {
        await job();
        if (!isStillValid()) return;
        setConfirm(undefined);
        setNotice(success);
      } catch (err) {
        if (!isStillValid()) return;
        if (!(err instanceof ApiError)) throw err;
        const data = err.data as { conflicts?: string[]; checkpoint_id?: string } | undefined;
        if (err.status === 409 && err.code === 'merge_conflict' && branch && data?.conflicts) {
          setReported(data.conflicts);
          return;
        }
        if (err.code === 'branch_changed') {
          setConfirm(undefined); setError(t('diffBranchChanged'));
          return;
        }
        if (err.status === 403 && !['unsafe_path', 'unsafe_git_config', 'merge_not_owned'].includes(String(err.code))) {
          setConfirm(undefined); update({ restricted: true });
          return;
        }
        if (err.code === 'git_auth_required') { setConfirm(undefined); setError(t('diffAuth')); return; }
        if (err.code === 'gh_unavailable' || err.code === 'gh_auth_required') {
          setConfirm(undefined); setStatus({ available: err.code === 'gh_auth_required', authenticated: false });
          return;
        }
        if (err.code === 'no_merge_in_progress') setReported(undefined);
        if (err.code === 'checkpoint_not_found') undoPoints.delete(workspace);
        if (data?.checkpoint_id) undoPoints.set(workspace, data.checkpoint_id);
        throw err;
      } finally {
        if (isStillValid()) changes.dispatchEvent(new Event(changed));
      }
    }, setError);
  }

  function confirmWrite(form: HTMLFormElement) {
    if (!confirm || locked || !isStillValid()) return;
    if (confirm.kind !== 'pr') setConfirm(undefined);
    if (confirm.kind === 'discard') {
      write(async () => undoPoints.set(workspace, await api.discard(confirm.path)));
      return;
    }
    if (confirm.kind === 'merge') {
      write(() => api.merge(confirm.branch, confirm.target), t('diffMerged'), base);
      return;
    }
    const fields = new FormData(form);
    write(async () => {
      const current = await readGitSummary(target, workspaceId);
      if (!isStillValid()) return;
      if (current.branch !== confirm.branch) {
        setConfirm(undefined);
        throw new Error(t('diffBranchChanged'));
      }
      if (confirm.kind === 'push') {
        const result = await api.push(confirm.branch);
        if (!isStillValid()) return;
        if (result.branch !== confirm.branch || result.remote !== PUSH_REMOTE) {
          setConfirm(undefined);
          throw new Error(t('diffAck'));
        }
      } else {
        const url = await api.pr(String(fields.get('title')), String(fields.get('body')), fields.has('draft'), confirm.branch);
        if (!isStillValid()) return;
        update({ pr: url });
      }
    }, confirm.kind === 'push' ? t('diffPushed', { branch: confirm.branch, remote: PUSH_REMOTE }) : '');
  }

  function insert(text: string) {
    if (busy || !fill?.(text)) return false;
    if (!matchMedia(desktop).matches) close();
    return true;
  }

  async function continueMerge() {
    if (busy || !source) return;
    const prompt = unresolved ? t('diffResolvePrompt', { branch: source, files: conflicts.join('\n') }) : '';
    const opened = branch ? primaryId && await openPrimary?.(primaryId, prompt)
      : thread ? insert(prompt) : await openPrimary?.(workspaceId, prompt);
    if (!opened) setError(t('diffPrimaryHint'));
  }

  // Only a filtered live response can infer Windows paths when the separator is absent.
  const accepted = patch?.path_separator ? patch.path_separator === '\\' : (!history && patch?.requested === path);
  const literal = (file: Pick<GitFileStatus, 'path' | 'orig_path'>) => file.path === path || file.orig_path === path;
  const selected = root == null && !directory.startsWith('/') && path?.includes('\\') && accepted
    && !patch?.files.some(literal) && !summary?.files?.some(literal) ? path.replaceAll('\\', '/') : path;
  const files = selected ? patch?.files.filter(file => file.path === selected || file.orig_path === selected) : patch?.files;
  const canPr = status?.available && status.authenticated;
  const busyHint = busy ? t('cmdBusy') : undefined;
  const lockHint = locked ? reason || busyHint || (loading ? t('readingData') : readError || t('cmdDiffLocked')) : undefined;
  const conflictHint = lockHint || (counts?.conflicted ? t('cmdDiffResolveFirst') : undefined);
  const prHint = !canPr ? t(!status ? 'readingData' : status.available ? 'diffGhLogin' : 'diffGhInstall') : undefined;
  const composerHint = busyHint || t(isolating ? 'diffIsolation' : 'cmdDiffComposer');
  const commitBlocked = locked || !!counts?.conflicted || (!counts?.staged && !summary?.merging) || !message.trim() || bytes > 8192;
  const action = confirm?.kind === 'discard' ? t('diffDiscard') : confirm?.kind === 'merge' ? t('diffMerge')
    : confirm?.kind === 'push' ? t('diffPush') : t('diffPr');
  return <Frame title={title} close={close} busy={busy}>
    <div class="diff-review">
      <div class="row wrap diff-toolbar">
        {(['unified', 'split'] as const).map(mode => <button key={mode} type="button" aria-pressed={split === (mode === 'split')}
          onClick={() => setSplit(mode === 'split')}>{t(mode === 'split' ? 'diffSplit' : 'diffUnified')}</button>)}
        <button type="button" disabled={loading || busy} title={loading ? t('readingData') : busyHint} onClick={() => {
          setError(''); setNotice(''); setStatus(undefined); refresh();
        }}>{loading ? t('readingData') : t('refresh')}</button>
        {path && <button type="button" onClick={() => setPath(undefined)}>{t('allFiles')}</button>}
      </div>
      {!!comments.length && <div class="row wrap diff-feedback">
        <button type="button" class="primary" disabled={!send || busy} title={!send || busy ? composerHint : undefined} onClick={() => {
          if (busy) return;
          setError('');
          send?.(commentsMarkdown(comments, summary?.head), () => change((session.comments ?? []).filter(note => !comments.includes(note))), setError);
        }}>{t('diffSend', { count: comments.length })}</button>
        <button type="button" disabled={!fill || busy} title={!fill || busy ? composerHint : undefined} onClick={() => {
          if (insert(commentsMarkdown(comments, summary?.head))) change([]);
        }}>{t('diffFill')}</button>
        {!history && onSecondLook && <button type="button" disabled={busy} onClick={() => onSecondLook(commentsMarkdown(comments, summary?.head))}>
          {t('secondLookOpen')}
        </button>}
        <button type="button" disabled={busy} title={busyHint} onClick={() => change([])}>{t('diffClear')}</button>
        <details>
          <summary>{t('diffReview')}</summary>
          {comments.map(note => <div class="diff-note row wrap" key={JSON.stringify([note.path, note.side, lineLabel(note), note.snippet])}>
            <code>{note.path}:{lineLabel(note)} ({t(note.side === 'old' ? 'diffOld' : 'diffNew')})</code>
            <p>{note.snippet}{'\n'}{note.comment}</p>
            <button type="button" disabled={busy} title={busyHint} onClick={() => change(comments.filter(item => item !== note))}>{t('diffDelete')}</button>
          </div>)}
        </details>
      </div>}
      {reason && <Notice>{reason}</Notice>}
      {isolating && <Notice>{t('diffIsolation')}</Notice>}
      {error && !confirm && <Notice error>{error}</Notice>}
      {notice && <Notice>{notice}</Notice>}
      {undo && <div class="row wrap diff-feedback" role="status">
        <small>{t('diffProtected')}</small>
        <button type="button" disabled={locked} title={lockHint} onClick={() => write(async () => {
          await api.undo(undo); undoPoints.delete(workspace);
        })}>{t('diffUndo')}</button>
      </div>}
      {owned && <div class="diff-conflicts" role="alert">
        <strong>{t(unresolved ? 'diffConflict' : 'diffMergeReady')}</strong>
        {unresolved && <pre>{conflicts.join('\n')}</pre>}
        <div class="row wrap">
          <button type="button" class="danger" style={danger} disabled={locked} title={lockHint} onClick={() => write(async () => {
            await api.abort(source); setReported(undefined);
          }, '', base || workspace)}>{t('diffAbort')}</button>
          {(unresolved || branch) && <button type="button" disabled={busy || demo || (branch || !thread ? !openPrimary : !fill)}
            title={busyHint || (demo ? t('diffDemo') : (branch || !thread ? !openPrimary : !fill) ? t('diffPrimaryHint') : undefined)} onClick={continueMerge}>
            {t(unresolved ? 'diffResolve' : 'diffOpenPrimary')}
          </button>}
        </div>
      </div>}
      <div class="diff-scroll">
        {readError && <Notice error>{readError}</Notice>}
        {summary && !summary.git_available && <Notice error>{t('noGit')}</Notice>}
        {summary?.git_available && !summary.is_git_repo && <Notice>{t('notRepo')}</Notice>}
        {summary?.is_git_repo && <>
          <div class="row wrap">
            {summary.branch && <span class="badge good">{summary.branch}</span>}
            {summary.head && <span class="badge">{summary.head.slice(0, 7)}</span>}
            {counts && <>
              <span class="badge">{t('stagedCount')} {counts.staged}</span>
              <span class="badge">{t('unstaged')} {counts.unstaged}</span>
              <span class="badge">{t('untracked')} {counts.untracked}</span>
              {counts.conflicted > 0 && <span class="badge danger">{t('conflicts')} {counts.conflicted}</span>}
            </>}
          </div>
          <div class="row wrap">
            {(['all', 'staged', 'unstaged'] as const).map(id => <button key={id} type="button" aria-pressed={scope === id}
              onClick={() => changeScope(id)}>{t(id)}</button>)}
            <label class="row"><input type="checkbox" checked={untracked}
              onChange={e => toggleUntracked(e.currentTarget.checked)}/>{t('includeUntracked')}</label>
          </div>
          <div class="row wrap">
            <button type="button" disabled={locked} title={lockHint} onClick={() => write(() => api.stage('*'))}>{t('diffStageAll')}</button>
            <button type="button" disabled={locked || !counts?.staged || !!counts.conflicted}
              title={conflictHint || (!counts?.staged ? t('cmdDiffStaged') : undefined)} onClick={() => write(() => api.unstage('*'))}>{t('diffUnstageAll')}</button>
          </div>
          {summary.truncated && <Notice>{t('truncatedList')}</Notice>}
          <div class="diff-list">
            {summary.files?.map(file => <div key={file.path} class="diff-item row wrap">
              <button type="button" aria-pressed={selected === file.path} onClick={() => setPath(selected === file.path ? undefined : file.path)}>
                <code>{file.index_status}{file.worktree_status}</code>{file.path}{file.redacted && t('redactedSuffix')}
              </button>
              <FileActions file={file} disabled={locked} hint={lockHint} stage={() => write(() => api.stage([file.path]))}
                unstage={() => write(() => api.unstage(file.index_status === 'R' && file.orig_path ? [file.orig_path, file.path] : [file.path]))}
                discard={() => { setError(''); setConfirm({ kind: 'discard', path: file.path }); }}/>
            </div>)}
          </div>
        </>}
        {selected && <code>{selected}</code>}
        {patch?.truncated && <Notice>{t('shortPatch')}</Notice>}
        {files?.length === 0 && <p class="empty">{path ? t('emptyPatch') : t('noChanges')}</p>}
        {files?.map(file => <DiffPane key={sessionKey + language + file.path} file={file} split={split} comments={comments} drafts={drafts} change={change} disabled={!!busy}/>)}
      </div>
      {summary?.is_git_repo && <div class="diff-writes">
        <textarea rows={2} value={message} aria-label={t('diffMessage')} placeholder={t('diffMessage')}
          disabled={locked} title={lockHint} style={{ overflowX: 'hidden', overflowWrap: 'anywhere' }} onInput={e => update({ message: e.currentTarget.value })}/>
        <div class="row wrap">
          <small class={bytes > 8192 ? 'badge danger' : ''}>{bytes} B / 8 KiB</small>
          <button type="button" disabled={!fill || locked} title={lockHint || (!fill ? composerHint : undefined)} onClick={() => insert(t('diffGeneratePrompt'))}>{t('diffGenerate')}</button>
          <button type="button" class="primary" disabled={commitBlocked} title={commitBlocked ? conflictHint || t('cmdDiffCommitHint') : undefined}
            onClick={() => write(async () => {
              await api.commit(message);
              if (session.message === message) update({ message: '' });
            }, t('diffCommitted'))}>
            {t('diffCommit')}
          </button>
        </div>
        {!branch && !loading && !readError && !history && !demo && <small class="muted">{t('cmdDiffManagedOnly')}</small>}
        {branch && <>
          <div class="row wrap">
            <button type="button" class="danger" style={danger} disabled={locked || !targetBranch || !!primary?.merging || !!reported}
              title={lockHint || (!targetBranch ? t('diffNoPrimary') : primary?.merging || reported ? t('cmdDiffFinishMerge') : undefined)}
              onClick={() => { setError(''); setConfirm({ kind: 'merge', branch, target: targetBranch }); }}>{t('diffMerge')}</button>
            <button type="button" class="danger" style={danger} disabled={locked} title={lockHint} onClick={() => { setError(''); setConfirm({ kind: 'push', branch }); }}>{t('diffPush')}</button>
            <button type="button" disabled={locked || !canPr} title={lockHint || prHint} onClick={() => { setError(''); setConfirm({ kind: 'pr', branch }); }}>{t('diffPr')}</button>
          </div>
          {!loading && !targetBranch && <small>{t('diffNoPrimary')}</small>}
          {status && !canPr && <small>{t(status.available ? 'diffGhLogin' : 'diffGhInstall')}</small>}
          {pr && <a href={pr} target="_blank" rel="noopener noreferrer">{pr}</a>}
        </>}
      </div>}
      {confirm && <Modal title={action} close={() => { setConfirm(undefined); setError(''); }} busy={busy}>
        <form class="stack" onSubmit={e => { e.preventDefault(); confirmWrite(e.currentTarget); }}>
          {confirm.kind !== 'pr' && <strong role="alert" style={danger}>{t('cmdDiffReviewTarget')}</strong>}
          {confirm.kind === 'discard' ? <p>{t('diffDiscardConfirm', { path: confirm.path })}</p>
            : confirm.kind === 'merge' ? <p>{t('diffMergeConfirm', { branch: confirm.branch, target: confirm.target })}</p>
            : confirm.kind === 'push' ? <p>{t('diffPushConfirm', { branch: confirm.branch, remote: PUSH_REMOTE })}</p>
            : <>
              <code>{confirm.branch}</code>
              <label class="field">{t('diffPrTitle')}<input name="title" required maxLength={512} disabled={busy}/></label>
              <label class="field">{t('diffPrBody')}<textarea rows={5} name="body" disabled={busy}/></label>
              <label class="row"><input type="checkbox" name="draft" disabled={busy}/>{t('diffPrDraft')}</label>
            </>}
          {error && <Notice error>{error}</Notice>}
          <div class="row wrap">
            <button type="button" autoFocus={confirm.kind !== 'pr'} disabled={busy} title={busyHint} onClick={() => { setConfirm(undefined); setError(''); }}>{t('cancel')}</button>
            <button type="submit" class={confirm.kind === 'pr' ? 'primary' : 'danger'} style={confirm.kind === 'pr' ? undefined : danger}
              disabled={locked || (confirm.kind === 'pr' && !canPr)} title={lockHint || (confirm.kind === 'pr' ? prHint : undefined)}>
              {t('cmdDiffConfirm', { action })}
            </button>
          </div>
        </form>
      </Modal>}
    </div>
  </Frame>;
}
